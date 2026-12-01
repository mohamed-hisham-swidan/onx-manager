from __future__ import annotations

import contextlib
import time

from app.core.persistence.db import database
from app.core.query_bus import Query, QueryHandler
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import default_provider_for_platform
from app.modules.server.infrastructure.providers import provider_factory
from app.modules.server.infrastructure.providers.base import ServerHandle
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId


class GetServerRuntimeDiagnosticsQuery(Query):
    server_id: str


class RuntimeDiagnosticsReadModel:
    def __init__(self, server_id: str, alive: bool, data: dict) -> None:
        self.server_id = server_id
        self.alive = alive
        self.data = data


class GetServerRuntimeDiagnosticsHandler(QueryHandler[GetServerRuntimeDiagnosticsQuery]):
    async def handle(self, query: GetServerRuntimeDiagnosticsQuery) -> RuntimeDiagnosticsReadModel:
        sid = ServerId(query.server_id)

        async with database.session_factory() as session:
            repo: ServerRepository = SQLServerRepository(session)
            server = await repo.get(sid)

        server_name = server.name
        supervisor = RuntimeSupervisor.get_for(query.server_id)
        provider_type = (
            server.runtime.provider
            if (server.runtime and server.runtime.provider)
            else default_provider_for_platform()
        )
        provider = provider_factory.get(provider_type)

        runtime_handle: str | None = None
        external_id: str | None = None
        port = None
        if server.runtime:
            external_id = server.runtime.external_id
            runtime_handle = external_id or None
        if server.properties:
            port = server.properties.port.value if hasattr(server.properties, "port") else 25565

        handle: ServerHandle | None = None
        if external_id:
            handle = ServerHandle(
                provider=provider_type,
                server_id=query.server_id,
                external_id=external_id,
            )

        alive = False
        pid = server.runtime.pid if server.runtime else None
        provider_status = None

        if handle:
            try:
                provider_status = (await provider.status(handle)).value
                alive = provider_status == "running"
                if alive:
                    pid_obj = await provider.get_runtime_pid(handle)
                    pid = pid_obj or pid
            except Exception:
                provider_status = "error"

        jvm_command = None
        if pid and alive:
            try:
                from app.modules.server.application.runtime_ownership import _get_java_cmdline

                jvm_command = _get_java_cmdline(pid)
            except Exception:
                pass

        port_owner = None
        if port:
            with contextlib.suppress(Exception):
                from app.modules.server.application.runtime_ownership import (
                    _pid_for_port,
                    _port_is_listening,
                )

                if _port_is_listening(port):
                    port_pid = _pid_for_port(port)
                    port_owner = f"pid={port_pid}" if port_pid else "unknown"

        owner_conflicts = []
        validation_chain = []
        try:
            from app.modules.server.application.runtime_ownership import RuntimeOwnershipManager

            async with database.session_factory() as diag_session:
                diag_repo: ServerRepository = SQLServerRepository(diag_session)
                mgr = RuntimeOwnershipManager(diag_repo)
                snapshot = await mgr.discover_all()
                for conflict in snapshot.conflicts:
                    affected = getattr(conflict, "affected_servers", None) or []
                    resource_sid = getattr(getattr(conflict, "resource", None), "server_id", None)
                    conflict_sid = getattr(conflict, "server_id", None)
                    if (
                        query.server_id not in affected
                        and conflict_sid != query.server_id
                        and resource_sid != query.server_id
                    ):
                        continue
                    owner_conflicts.append(
                        {
                            "reason": conflict.reason.value,
                            "detail": conflict.detail,
                            "auto_resolvable": conflict.auto_resolvable,
                        }
                    )
                validation = await mgr.validate_runtime(query.server_id)
                validation_chain = validation.chain
        except Exception:
            pass

        if supervisor and supervisor.is_running:
            uptime = supervisor.uptime
        elif (
            server.runtime
            and server.status
            and server.status.value in ("running", "starting")
        ):
            started_at = server.runtime.start_time or server.runtime.running_start_time
            if started_at:
                uptime = max(0.0, time.time() - started_at)
            elif server.runtime.uptime_seconds and server.runtime.uptime_seconds > 0:
                uptime = float(server.runtime.uptime_seconds)
            else:
                uptime = 0.0
        else:
            uptime = 0.0

        diag_data = {
            "server_id": query.server_id,
            "server_name": server_name,
            "status": server.status.value if server.status else "unknown",
            "alive": alive,
            "pid": pid,
            "provider": provider_type,
            "uptime_seconds": uptime,
            "heartbeat_age_seconds": (time.time() - supervisor.last_heartbeat)
            if (supervisor and supervisor.is_running)
            else None,
            "startup_duration_seconds": supervisor.start_duration
            if (supervisor and supervisor.is_running)
            else None,
            "restart_count": server.runtime.restart_count if server.runtime else 0,
            "failure_code": None,
            "failure_reason": None,
            "last_logs": None,
            "last_exception": None,
            "last_verification_timestamp": time.time(),
            "supervised": RuntimeSupervisor.is_supervised(query.server_id),
            "runtime_handle": runtime_handle,
            "provider_status": provider_status,
            "last_crash_time": server.runtime.last_crash_time if server.runtime else None,
            "port": port,
            "port_owner": port_owner,
            "tmux_session": runtime_handle,
            "jvm_command": jvm_command,
            "owner_conflicts": owner_conflicts,
            "validation_chain": validation_chain,
        }

        return RuntimeDiagnosticsReadModel(
            server_id=query.server_id,
            alive=alive,
            data=diag_data,
        )
