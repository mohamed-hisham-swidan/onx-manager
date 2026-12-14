"""Atomic host port-set allocator for P4."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import logging
import os
import re
import socket
import subprocess
from collections.abc import Sequence
from typing import Any

from sqlalchemy import delete, select

from app.core.exceptions import (
    DuplicatePortSetError,
    PortAllocationExhaustedError,
    ServerModeVersioningDisabledError,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerRuntimeModel,
    ServerTestRunModel,
)

logger = logging.getLogger(__name__)

_ALLOCATED_PORTS: set[int] = set()
_DOCKER_PUBLISHED_PORT_RE = re.compile(
    r"(?:^|,\s*)(?:(?:\[[^\]]+\]|[0-9a-fA-F:.]+):)?"
    r"(\d+)(?:-(\d+))?->\d+(?:-\d+)?/(tcp|udp)\b"
)


def _parse_published_bindings(ports_spec: str) -> set[tuple[int, str]]:
    bindings = set()
    for match in _DOCKER_PUBLISHED_PORT_RE.finditer(ports_spec):
        start = int(match[1])
        end = int(match[2]) if match[2] else start
        if 1 <= start <= end <= 65535:
            bindings.update((port, match[3]) for port in range(start, end + 1))
    return bindings


def parse_docker_published_ports(ports_spec: str) -> set[int]:
    """Return port numbers for consumers conservatively reserving both protocols."""
    return {port for port, _ in _parse_published_bindings(ports_spec)}


def _observe_docker_published_bindings(
    exclude_containers: set[str] | None = None,
) -> set[tuple[int, str]]:
    """Observe current Docker publishes; an unavailable daemon is not a reservation."""
    excluded = {c.strip() for c in (exclude_containers or ()) if c}
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Ports}}"],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except FileNotFoundError:
        logger.debug("Docker CLI unavailable; no published ports observed")
        return set()
    except (OSError, subprocess.SubprocessError):
        return set()
    if proc.returncode != 0 or not proc.stdout:
        return set()

    bindings = set()
    for line in proc.stdout.splitlines():
        if "\t" in line:
            name, port_spec = line.split("\t", 1)
            if name.strip() in excluded:
                continue
        else:
            port_spec = line
        bindings.update(_parse_published_bindings(port_spec))
    return bindings


def get_live_docker_published_ports(
    exclude_containers: set[str] | None = None,
) -> set[int]:
    return {port for port, _ in _observe_docker_published_bindings(exclude_containers)}


async def async_get_live_docker_published_ports(
    exclude_containers: set[str] | None = None,
) -> set[int]:
    """Async wrapper around ``get_live_docker_published_ports``."""
    return await asyncio.to_thread(get_live_docker_published_ports, exclude_containers)


def is_host_port_free(port: int, *, protocol: str | None = None) -> bool:
    """Probe local bind availability; this is not a reservation on Docker or a router."""
    if os.name != "posix":
        raise ServerModeVersioningDisabledError()
    return probe_os_port_free(port, protocol=protocol)


def probe_os_port_free(port: int, *, protocol: str | None = None) -> bool:
    """Check wildcard binds without SO_REUSEADDR; skip unavailable address families."""
    for proto, kind in (("tcp", socket.SOCK_STREAM), ("udp", socket.SOCK_DGRAM)):
        if protocol is not None and protocol != proto:
            continue
        for family, host in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
            try:
                with socket.socket(family, kind) as sock:
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind((host, port))
            except OSError as exc:
                if family == socket.AF_INET6 and exc.errno in (
                    errno.EAFNOSUPPORT, errno.EPROTONOSUPPORT, errno.EADDRNOTAVAIL,
                ):
                    continue
                return False
    return True


def _bindings_from_mapping(data: Any) -> set[tuple[int, str]]:
    bindings: set[tuple[int, str]] = set()
    if not isinstance(data, dict):
        return bindings
    for key, protocol in (("game_port", "tcp"), ("rcon_port", "tcp"), ("query_port", "udp")):
        if (value := data.get(key)) is not None:
            with contextlib.suppress(TypeError, ValueError):
                bindings.add((int(value), protocol))
    plugin_ports = data.get("plugin_ports")
    if isinstance(plugin_ports, dict):
        for value in plugin_ports.values():
            with contextlib.suppress(TypeError, ValueError):
                bindings.add((int(value), "tcp"))
    return bindings


def _ports_from_mapping(data: Any) -> set[int]:
    return {port for port, _ in _bindings_from_mapping(data)}


async def _collect_reserved_bindings(
    session: Any,
    *,
    exclude_branch_id: str | None = None,
    exclude_runtime_id: str | None = None,
    exclude_server_id: str | None = None,
    include_docker_ports: bool = False,
) -> set[tuple[int, str]]:
    from app.modules.exposure.infrastructure.models import ServerRegisteredPortModel
    from app.modules.server.infrastructure.providers.docker import _read_persisted_rcon_port

    reserved: set[tuple[int, str]] = set()
    owners = set()

    result = await session.execute(select(ServerModel))
    servers = result.scalars().all()
    for server in servers:
        if exclude_server_id is not None and server.id == exclude_server_id:
            continue
        owners.add(server.id)
        if getattr(server, "port", None) is not None:
            reserved.add((int(server.port), "tcp"))
        if getattr(server, "deployment_port", None) is not None:
            reserved.add((int(server.deployment_port), "tcp"))
        # Reserve active server RCON port (persisted or deterministic offset)
        if getattr(server, "status", None) in ("starting", "running"):
            root_path = getattr(server, "root_path", None)
            persisted_rcon = _read_persisted_rcon_port(server.id, root_path) if root_path else None
            if persisted_rcon is not None:
                reserved.add((persisted_rcon, "tcp"))
            elif getattr(server, "port", None) is not None:
                reserved.add((25575 + (int(server.port) - 25565), "tcp"))
            else:
                reserved.add((25575, "tcp"))

    for port, protocol, owner in await session.execute(
        select(
            ServerRegisteredPortModel.port,
            ServerRegisteredPortModel.protocol,
            ServerRegisteredPortModel.server_id,
        )
    ):
        if owner in owners:
            reserved.add((port, protocol))

    result = await session.execute(select(ServerBranchModel))
    for branch in result.scalars().all():
        if exclude_branch_id is not None and branch.id == exclude_branch_id:
            continue
        if getattr(branch, "status", None) in ("archived", "deleted"):
            continue
        if getattr(branch, "runtime_status", None) in ("crashed", "terminated"):
            continue
        reserved.update(_bindings_from_mapping(getattr(branch, "port_set_json", None)))

    result = await session.execute(select(ServerRuntimeModel))
    for runtime in result.scalars().all():
        if exclude_runtime_id is not None and runtime.id == exclude_runtime_id:
            continue
        status = getattr(runtime, "status", None)
        if status not in ("starting", "running"):
            continue
        if getattr(runtime, "port", None) is not None:
            reserved.add((int(runtime.port), "tcp"))
        reserved.update(_bindings_from_mapping(getattr(runtime, "port_set_json", None)))

    result = await session.execute(select(ServerTestRunModel))
    for run in result.scalars().all():
        status = getattr(run, "status", None)
        if status not in ("PENDING", "BOOTING", "RUNNING"):
            continue
        if getattr(run, "ephemeral_port", None) is not None:
            reserved.add((int(run.ephemeral_port), "tcp"))
        reserved.update(_bindings_from_mapping(getattr(run, "port_set_json", None)))

    if include_docker_ports:
        reserved.update(await asyncio.to_thread(_observe_docker_published_bindings))

    return reserved


async def _collect_reserved_ports(
    session: Any,
    *,
    exclude_branch_id: str | None = None,
    exclude_runtime_id: str | None = None,
    exclude_server_id: str | None = None,
    include_docker_ports: bool = False,
) -> set[int]:
    return {
        port for port, _ in await _collect_reserved_bindings(
            session, exclude_branch_id=exclude_branch_id, exclude_runtime_id=exclude_runtime_id,
            exclude_server_id=exclude_server_id, include_docker_ports=include_docker_ports,
        )
    }


async def validate_port_set_atomic(
    session: Any,
    candidate: HostPortSet,
    *,
    exclude_branch_id: str | None = None,
    exclude_runtime_id: str | None = None,
    check_os_ports: bool = True,
) -> None:
    if os.name != "posix":
        raise ServerModeVersioningDisabledError()
    reserved = await _collect_reserved_bindings(
        session,
        exclude_branch_id=exclude_branch_id,
        exclude_runtime_id=exclude_runtime_id,
        include_docker_ports=check_os_ports,
    )
    conflicting: list[int] = []
    for port, protocol in _bindings_from_mapping(candidate.to_dict()):
        if (port, protocol) in reserved:
            conflicting.append(port)
            continue
        if check_os_ports and not is_host_port_free(port, protocol=protocol):
            conflicting.append(port)
    if conflicting:
        raise DuplicatePortSetError(
            "Duplicate port set",
            conflicting_ports=sorted(set(conflicting)),
        )


async def allocate_port_set(
    session: Any,
    *,
    include_query: bool = False,
    plugin_port_names: Sequence[str] = (),
    start_port: int = 25600,
    end_port: int = 35599,
    check_os_ports: bool = True,
) -> HostPortSet:
    if os.name != "posix":
        raise ServerModeVersioningDisabledError()
    reserved = await _collect_reserved_bindings(session, include_docker_ports=check_os_ports)
    protocols = ["tcp", "tcp"]
    if include_query:
        protocols.append("udp")
    protocols.extend("tcp" for _ in plugin_port_names)

    free_ports: list[int] = []
    for protocol in protocols:
        for port in range(start_port, end_port + 1):
            if port in _ALLOCATED_PORTS or port in free_ports or (port, protocol) in reserved:
                continue
            if check_os_ports and not is_host_port_free(port, protocol=protocol):
                continue
            free_ports.append(port)
            break

    if len(free_ports) < len(protocols):
        raise PortAllocationExhaustedError("Port allocation exhausted")

    game_port = free_ports[0]
    rcon_port = free_ports[1]
    idx = 2
    query_port = None
    if include_query:
        query_port = free_ports[idx]
        idx += 1
    plugin_ports: dict[str, int] = {}
    for name in plugin_port_names:
        plugin_ports[name] = free_ports[idx]
        idx += 1

    _ALLOCATED_PORTS.update(free_ports)

    return HostPortSet(
        game_port=game_port,
        rcon_port=rcon_port,
        query_port=query_port,
        plugin_ports=plugin_ports,
    )


def release_port_set(port_set: HostPortSet | dict[str, Any] | None) -> None:
    """Remove a stopped/dead runtime's ports from the in-process allocated set."""
    if port_set is None:
        return
    try:
        if isinstance(port_set, dict):
            ports = {port for port, _ in _bindings_from_mapping(port_set)}
        else:
            ports = set(port_set.all_host_ports())
    except Exception:
        ports = set()
    _ALLOCATED_PORTS.difference_update(ports)


async def reclaim_dead_port_reservations(session: Any) -> dict[str, int]:
    """Reclaim dead/orphaned port reservations across servers, branches, runtimes, and test runs.

    Safe to run during startup reconciliation and maintenance. Tolerates missing
    tables via nested savepoints.
    """
    from sqlalchemy.exc import OperationalError

    from app.modules.exposure.infrastructure.models import ServerRegisteredPortModel
    from app.modules.server.infrastructure.providers.docker import _remove_persisted_rcon_port

    summary: dict[str, int] = {
        "orphaned_branches": 0,
        "orphaned_runtimes": 0,
        "orphaned_test_runs": 0,
        "orphaned_registered_ports": 0,
        "cleared_dead_port_sets": 0,
        "healed_deployment_ports": 0,
        "cleared_rcon_files": 0,
    }

    servers = (await session.execute(select(ServerModel))).scalars().all()
    valid_server_ids = {s.id for s in servers}

    # 1. Heal stale deployment_port and remove stale RCON files for non-active servers
    for srv in servers:
        if srv.status not in ("running", "starting", "stopping"):
            if srv.port is not None and srv.deployment_port != srv.port:
                srv.deployment_port = srv.port
                summary["healed_deployment_ports"] += 1
            if _remove_persisted_rcon_port(srv.id, srv.root_path):
                summary["cleared_rcon_files"] += 1

    async def _run_nested(fn: Any) -> None:
        try:
            async with session.begin_nested():
                await fn()
        except OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise

    # 2. Delete orphaned registered ports for deleted servers
    async def _clean_registered_ports() -> None:
        stmt = (
            delete(ServerRegisteredPortModel).where(
                ServerRegisteredPortModel.server_id.not_in(valid_server_ids)
            )
            if valid_server_ids
            else delete(ServerRegisteredPortModel)
        )
        res = await session.execute(stmt)
        summary["orphaned_registered_ports"] = res.rowcount or 0

    await _run_nested(_clean_registered_ports)

    # 3. Reclaim orphaned & dead ServerRuntimeModel rows
    async def _clean_runtimes() -> None:
        runtimes = (await session.execute(select(ServerRuntimeModel))).scalars().all()
        orphan_ids: list[str] = []
        for rt in runtimes:
            if rt.server_id not in valid_server_ids:
                release_port_set(getattr(rt, "port_set_json", None))
                orphan_ids.append(rt.id)
            elif getattr(rt, "status", None) in ("crashed", "terminated"):
                if getattr(rt, "port_set_json", None) is not None:
                    release_port_set(rt.port_set_json)
                    rt.port_set_json = None
                    summary["cleared_dead_port_sets"] += 1
        if orphan_ids:
            res = await session.execute(
                delete(ServerRuntimeModel).where(ServerRuntimeModel.id.in_(orphan_ids))
            )
            summary["orphaned_runtimes"] = res.rowcount or 0

    await _run_nested(_clean_runtimes)

    # 4. Reclaim orphaned & dead ServerBranchModel rows
    async def _clean_branches() -> None:
        branches = (await session.execute(select(ServerBranchModel))).scalars().all()
        orphan_ids: list[str] = []
        for br in branches:
            if br.server_id not in valid_server_ids:
                release_port_set(getattr(br, "port_set_json", None))
                orphan_ids.append(br.id)
            elif (
                getattr(br, "status", None) in ("archived", "deleted")
                or getattr(br, "runtime_status", None) in ("crashed", "terminated")
            ):
                if getattr(br, "port_set_json", None) is not None:
                    release_port_set(br.port_set_json)
                    br.port_set_json = None
                    summary["cleared_dead_port_sets"] += 1
        if orphan_ids:
            res = await session.execute(
                delete(ServerBranchModel).where(ServerBranchModel.id.in_(orphan_ids))
            )
            summary["orphaned_branches"] = res.rowcount or 0

    await _run_nested(_clean_branches)

    # 5. Reclaim orphaned & terminal ServerTestRunModel port reservations
    async def _clean_test_runs() -> None:
        runs = (await session.execute(select(ServerTestRunModel))).scalars().all()
        orphan_ids: list[str] = []
        for run in runs:
            if run.server_id not in valid_server_ids:
                release_port_set(getattr(run, "port_set_json", None))
                orphan_ids.append(run.id)
            elif getattr(run, "status", None) not in ("PENDING", "BOOTING", "RUNNING"):
                if getattr(run, "port_set_json", None) is not None:
                    release_port_set(run.port_set_json)
                    run.port_set_json = None
                    summary["cleared_dead_port_sets"] += 1
        if orphan_ids:
            res = await session.execute(
                delete(ServerTestRunModel).where(ServerTestRunModel.id.in_(orphan_ids))
            )
            summary["orphaned_test_runs"] = res.rowcount or 0

    await _run_nested(_clean_test_runs)

    await session.flush()
    return summary
