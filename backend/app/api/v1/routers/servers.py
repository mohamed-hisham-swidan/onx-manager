import secrets
import shutil
import zipfile
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile
from starlette.concurrency import run_in_threadpool

from app.api.deps import (
    get_command_bus,
    get_current_user,
    get_event_bus,
    get_query_bus,
    require_admin_or_owner,
    require_server_permission,
)
from app.api.errors import check_command_result
from app.api.v1.routers.versioning import get_branch_runtime_service
from app.api.v1.schemas.import_server import (
    ImportServerRequest,
    ScanDirectoryRequest,
    ScanResult,
)
from app.api.v1.schemas.server import (
    ClaimLocalhostResponse,
    CommandRequest,
    ConsoleResponse,
    CrashReportSummaryResponse,
    ReconcileRequest,
    ReconciliationResultResponse,
    RuntimeDiagnosticsResponse,
    RuntimeOwnershipResponse,
    ServerActionRequest,
    ServerCreateRequest,
    ServerDetailResponse,
    ServerResponse,
    ServerUpdateRequest,
    ValidationChainResponse,
)
from app.core.authorization import accessible_server_ids_for_user
from app.core.command_bus import CommandBus, CommandResult
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError, PermissionDenied
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.health.application import GetServerCrashReportsQuery
from app.modules.server.application import (
    CreateServerCommand,
    DeleteServerCommand,
    GetServerConsoleQuery,
    GetServerQuery,
    GetServerRuntimeDiagnosticsQuery,
    ImportServerCommand,
    ListServersQuery,
    RestartServerCommand,
    RetryProvisioningCommand,
    StartServerCommand,
    StopServerCommand,
    UpdateServerConfigCommand,
)
from app.modules.server.application.services.import_service import (
    _safe_extract_zip,
    get_effective_server_dir,
    scan_server_directory,
)
from app.modules.server.infrastructure.models import ServerModel

router = APIRouter(prefix="/api/v1/servers", tags=["servers"])

__all__ = ["router"]


@router.get("/available-port")
async def get_available_port(
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:create"))],
) -> dict:
    from sqlalchemy import select

    async with database.session_factory() as session:
        result = await session.execute(select(ServerModel.port))
        used_ports = {row[0] for row in result}
    port = 25565
    while port in used_ports and port < 65535:
        port += 1
    return {"port": port}


def _require_server_key_action(
    user: dict, action: Literal["read", "start", "stop", "restart"]
) -> None:
    """Narrow fleet listing and shared RBAC power permission to the issued key action."""
    if user.get("auth_type") != "api_key" or not user.get("api_key_had_explicit_scope"):
        return
    allowed = {
        "global:*", "global.*", "admin:full", "server:*", "global.servers.manage",
        "server:write", f"server:{action}",
    }
    if allowed.isdisjoint(user["permissions"]):
        raise PermissionDenied(f"API key lacks server:{action}")


@router.get("", response_model=list[ServerResponse])
async def list_servers(
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    current_user: Annotated[dict, Depends(get_current_user)],
    status: str | None = Query(None),
    group_id: str | None = Query(None),
    name_search: str | None = Query(None),
    minecraft_version: str | None = Query(None),
) -> list[ServerResponse]:
    _require_server_key_action(current_user, "read")
    allowed = accessible_server_ids_for_user(current_user)
    if allowed is not None and not allowed:
        return []
    q = ListServersQuery(
        status=status,
        group_id=group_id,
        name_search=name_search,
        minecraft_version=minecraft_version,
        allowed_server_ids=list(allowed) if allowed is not None else None,
    )
    servers = await query_bus.ask(q)
    return [ServerResponse(**s.__dict__) for s in servers]


@router.post("", response_model=dict, status_code=201)
async def create_server(
    body: ServerCreateRequest,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    current_user: Annotated[dict, Depends(require_admin_or_owner("server:create"))],
) -> dict:
    cmd = CreateServerCommand(
        creator_id=current_user.get("user_id"),
        name=body.name,
        server_type=body.server_type,
        minecraft_version=body.minecraft_version,
        min_memory_mb=body.min_memory_mb,
        max_memory_mb=body.max_memory_mb,
        port=body.port,
        motd=body.motd,
        max_players=body.max_players,
        gamemode=body.gamemode,
        difficulty=body.difficulty,
        spawn_protection=body.spawn_protection,
        pvp=body.pvp,
        enable_command_block=body.enable_command_block,
        online_mode=body.online_mode,
        whitelist=body.whitelist,
        view_distance=body.view_distance,
        simulation_distance=body.simulation_distance,
        java_args=body.java_args,
        group_id=body.group_id,
        install_dir=body.install_dir,
        provider=body.provider,
        startup_timeout_seconds=body.startup_timeout_seconds,
        mode=body.mode,
        async_provisioning=True,
    )
    result = await command_bus.send(cmd)
    return check_command_result(result)


def _process_and_scan_zip(
    zip_path: Path, staging_dir: Path, import_id: str | None = None
) -> ScanResult:
    try:
        with zipfile.ZipFile(str(zip_path), "r") as zf:
            uncompressed_total = sum(m.file_size for m in zf.infolist())
    except zipfile.BadZipFile as e:
        raise HTTPException(
            status_code=400, detail=f"Corrupted or invalid zip file: {e}"
        ) from e

    try:
        free_bytes = shutil.disk_usage(str(staging_dir)).free
    except OSError:
        free_bytes = 0

    if free_bytes < uncompressed_total:
        raise HTTPException(
            status_code=507,
            detail="Insufficient disk space on host to extract server archive",
        )

    extracted_dir = staging_dir / "extracted"
    extracted_dir.mkdir(parents=True, exist_ok=True)

    try:
        _safe_extract_zip(zip_path, extracted_dir)
    except (zipfile.BadZipFile, NotImplementedError) as e:
        raise HTTPException(
            status_code=400, detail=f"Corrupted or invalid zip file: {e}"
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    effective_dir = get_effective_server_dir(extracted_dir)

    try:
        result = _scan_staged_directory(effective_dir, import_id or staging_dir.name)
        zip_path.unlink()
        return result
    except (NotADirectoryError, ValueError) as e:
        raise HTTPException(
            status_code=400, detail=f"Failed to scan extracted server: {e}"
        ) from e


def _scan_staged_directory(target_dir: Path, import_id: str) -> ScanResult:
    result = scan_server_directory(str(target_dir), require_launch=True)
    return ScanResult(**result, import_id=import_id)


def _import_staging_directory(import_id: str) -> Path:
    staging_root = Path(AppSettings().import_staging_dir).resolve()
    staging_dir = staging_root / import_id
    if staging_dir.resolve() != staging_dir:
        raise HTTPException(status_code=400, detail="Invalid import staging directory")
    if not staging_dir.is_dir():
        raise HTTPException(status_code=404, detail="Import staging directory not found or expired")
    return staging_dir


def _import_source(staging_dir: Path) -> Path:
    extracted = staging_dir / "extracted"
    if extracted.is_symlink() or extracted.is_junction():
        raise HTTPException(status_code=400, detail="Invalid extracted directory")
    return get_effective_server_dir(extracted) if extracted.is_dir() else staging_dir


@router.post("/scan", response_model=ScanResult)
async def scan_directory(
    body: ScanDirectoryRequest,
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
) -> ScanResult:
    staging_dir = _import_staging_directory(body.import_id)
    try:
        return await run_in_threadpool(
            _scan_staged_directory, _import_source(staging_dir), body.import_id
        )
    except (NotADirectoryError, ValueError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/import/upload", response_model=ScanResult)
async def upload_and_scan_server_archive(
    file: Annotated[UploadFile, File(...)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
) -> ScanResult:
    filename = file.filename or ""
    if not filename.lower().endswith(".zip"):
        raise HTTPException(
            status_code=400, detail="Only .zip archives are supported for server import"
        )

    settings = AppSettings()
    max_mb = settings.import_max_zip_size_mb
    max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0

    import_id = secrets.token_hex(8)
    staging_dir = Path(settings.import_staging_dir).resolve() / import_id
    staging_dir.mkdir(parents=True, mode=0o700)
    zip_path = staging_dir / "upload.zip"

    try:
        total_bytes = 0
        chunk_size = 1024 * 1024  # 1MB chunks
        with open(zip_path, "wb") as f_out:
            while chunk := await file.read(chunk_size):
                total_bytes += len(chunk)
                if max_bytes > 0 and total_bytes > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=(
                            f"Uploaded archive exceeds the maximum allowed size of {max_mb} MB"
                        ),
                    )
                f_out.write(chunk)

        return await run_in_threadpool(_process_and_scan_zip, zip_path, staging_dir, import_id)

    except (HTTPException, MCSError):
        shutil.rmtree(str(staging_dir), ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(str(staging_dir), ignore_errors=True)
        raise HTTPException(status_code=500, detail="Failed to process archive") from exc


@router.post("/import", response_model=dict, status_code=201)
async def import_server(
    body: ImportServerRequest,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
) -> dict:
    staging_dir = _import_staging_directory(body.import_id)
    try:
        source_dir = _import_source(staging_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if source_dir == staging_dir and (staging_dir / "upload.zip").is_file():
        source_dir = staging_dir / "upload.zip"

    cmd = ImportServerCommand(
        creator_id=current_user.get("user_id"),
        source_path=str(source_dir),
        name=body.name,
        server_type=body.server_type,
        minecraft_version=body.minecraft_version,
        min_memory_mb=body.min_memory_mb,
        max_memory_mb=body.max_memory_mb,
        port=body.port,
        motd=body.motd,
        max_players=body.max_players,
        gamemode=body.gamemode,
        difficulty=body.difficulty,
        spawn_protection=body.spawn_protection,
        pvp=body.pvp,
        enable_command_block=body.enable_command_block,
        online_mode=body.online_mode,
        whitelist=body.whitelist,
        view_distance=body.view_distance,
        simulation_distance=body.simulation_distance,
        mode=body.mode,
        provider=body.provider,
    )
    result = await command_bus.send(cmd)
    return check_command_result(result)


@router.get("/{server_id}", response_model=ServerDetailResponse)
async def get_server(
    server_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
    branch: str | None = Query(default=None),
) -> ServerDetailResponse:
    result = await query_bus.ask(GetServerQuery(server_id=server_id, branch_name=branch))
    return ServerDetailResponse(**result.__dict__)


@router.patch("/{server_id}", response_model=dict)
async def update_server(
    server_id: str,
    body: ServerUpdateRequest,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.settings"))],
    branch: str | None = Query(default=None),
) -> dict:
    has_startup_timeout = "startup_timeout_seconds" in body.model_fields_set
    cmd = UpdateServerConfigCommand(
        server_id=server_id,
        branch_name=branch,
        name=body.name,
        properties=body.properties,
        min_memory_mb=body.min_memory_mb,
        max_memory_mb=body.max_memory_mb,
        cpu_cores=body.cpu_cores,
        cpu_affinity=body.cpu_affinity,
        java_args=body.java_args,
        startup_timeout_seconds=body.startup_timeout_seconds,
        update_startup_timeout=has_startup_timeout,
    )
    result = await command_bus.send(cmd)
    return check_command_result(result)


@router.delete("/{server_id}/settings/pending", response_model=dict)
async def discard_pending_settings(
    server_id: str,
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.settings"))],
) -> dict:
    from app.core.exceptions import NotFoundError
    from app.modules.server.application.branch_settings import discard_pending_settings_branch
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.shared.value_objects import ServerId

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        server = await repo.get(ServerId(server_id))
        if server is None:
            raise NotFoundError(f"Server '{server_id}' not found")
        discarded = await discard_pending_settings_branch(session, server)
        await session.commit()
    return {"server_id": server_id, "discarded": discarded}


@router.delete("/{server_id}", status_code=204)
async def delete_server(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:delete"))],
    backup_disposition: Literal["archive", "delete"] | None = Query(default=None),
    template_disposition: Literal["archive", "delete"] | None = Query(default=None),
) -> None:
    result = await command_bus.send(
        DeleteServerCommand(
            server_id=server_id,
            backup_disposition=backup_disposition,
            template_disposition=template_disposition,
        )
    )
    check_command_result(result)


async def _begin_power_operation(
    event_bus: EventBus | None,
    *,
    op_type: str,
    server_id: str,
    actor_id: str,
    timeout_seconds: int,
) -> tuple[Any, str | None]:
    """Create a tracked operation for a server power action from this router."""
    try:
        import contextlib as _ctx

        from app.modules.operations.application.services.operation_service import (
            get_operation_service,
        )

        server_name = None
        with _ctx.suppress(Exception):
            async with database.session_factory() as session:
                row = await session.get(ServerModel, server_id)
                if row is not None:
                    server_name = getattr(row, "name", None)

        eff_bus = event_bus if event_bus is not None else await get_event_bus()
        op_service = get_operation_service(eff_bus)
        op = await op_service.create_operation(
            type=op_type,
            target_type="server",
            target_id=server_id,
            actor_id=actor_id,
            timeout_seconds=timeout_seconds,
            metadata={
                "kind": op_type.lower(),
                "server_name": server_name,
                "branch": "main",
            },
            initial_steps=[
                {"step_id": "MAIN", "sequence": 1, "message_key": op_type.lower()}
            ],
        )
        with _ctx.suppress(Exception):
            await op_service.start_step(op.id, "MAIN")
        return op_service, op.id
    except Exception:
        return None, None


async def _finish_power_operation(
    op_service: Any, operation_id: str | None, *, failed: bool, error: str = ""
) -> None:
    if op_service is None or not operation_id:
        return
    import contextlib as _ctx

    with _ctx.suppress(Exception):
        if failed:
            await op_service.fail_operation(operation_id, "OPERATION_FAILED", error)
        else:
            await op_service.complete_step(operation_id, "MAIN")
            await op_service.complete_operation(operation_id)


async def _send_tracked_power_command(
    event_bus: EventBus | None,
    *,
    op_type: str,
    server_id: str,
    actor_id: str,
    timeout_seconds: int,
    command: Any,
    command_bus: CommandBus,
) -> dict:
    op_service, operation_id = await _begin_power_operation(
        event_bus,
        op_type=op_type,
        server_id=server_id,
        actor_id=actor_id,
        timeout_seconds=timeout_seconds,
    )
    try:
        result = await command_bus.send(command)
        data = check_command_result(result)
    except Exception as exc:
        await _finish_power_operation(
            op_service, operation_id, failed=True, error=str(exc)
        )
        raise
    await _finish_power_operation(op_service, operation_id, failed=False)
    if isinstance(data, dict) and operation_id:
        data.setdefault("operation_id", operation_id)
    return data


def _power_actor_id(current_user: dict) -> str:
    return str(
        current_user.get("user_id") or current_user.get("id") or current_user.get("sub") or ""
    )


@router.post("/{server_id}/start", response_model=dict)
async def start_server(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.power"))],
    event_bus: Annotated[EventBus | None, Depends(get_event_bus)],
    start_on_last_commit: bool = False,
) -> dict:
    from app.modules.operations.domain.enums import OperationType

    _require_server_key_action(_current_user, "start")
    return await _send_tracked_power_command(
        event_bus,
        op_type=OperationType.START_SERVER.value,
        server_id=server_id,
        actor_id=_power_actor_id(_current_user),
        timeout_seconds=1800,
        command=StartServerCommand(server_id=server_id, start_on_last_commit=start_on_last_commit),
        command_bus=command_bus,
    )


@router.post("/{server_id}/stop", response_model=dict)
async def stop_server(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.power"))],
    event_bus: Annotated[EventBus | None, Depends(get_event_bus)],
    body: Annotated[ServerActionRequest | None, Body()] = None,
) -> dict:
    from app.modules.operations.domain.enums import OperationType

    _require_server_key_action(_current_user, "stop")
    reason = body.reason if body is not None else ""
    return await _send_tracked_power_command(
        event_bus,
        op_type=OperationType.STOP_SERVER.value,
        server_id=server_id,
        actor_id=_power_actor_id(_current_user),
        timeout_seconds=600,
        command=StopServerCommand(server_id=server_id, reason=reason),
        command_bus=command_bus,
    )


def _require_isolation_role(user: dict) -> None:
    from app.core.authorization import is_owner_context

    if user.get("auth_type") == "api_key" and not {
        "admin:full", "global:*", "global.*"
    }.intersection(user.get("permissions", [])):
        raise PermissionDenied("Emergency isolation requires full administrative scope")
    roles = {str(role).lower() for role in user.get("roles", [])}
    if user.get("db_resolved"):
        roles = {str(user.get("global_role")).lower()}
    if not is_owner_context(user) and "admin" not in roles:
        raise PermissionDenied("Only an owner or administrator can isolate a server")


@router.get("/{server_id}/isolation", response_model=dict)
async def get_server_isolation(
    server_id: str,
    current_user: Annotated[dict, Depends(require_admin_or_owner("admin:full"))],
) -> dict:
    from app.modules.exposure.application.isolation import isolation_status

    _require_isolation_role(current_user)
    return {"isolated": await isolation_status(server_id)}


@router.post("/{server_id}/isolation", response_model=dict)
async def isolate_server_network(
    server_id: str,
    current_user: Annotated[dict, Depends(require_admin_or_owner("admin:full"))],
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    event_bus: Annotated[EventBus | None, Depends(get_event_bus)],
    runtime_service: Annotated[Any, Depends(get_branch_runtime_service)],
) -> dict:
    from app.modules.exposure.application.isolation import isolate_server

    _require_isolation_role(current_user)
    await isolate_server(
        server_id, _power_actor_id(current_user), command_bus, event_bus, runtime_service
    )
    return {"isolated": True}


@router.post("/{server_id}/restart", response_model=dict)
async def restart_server(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.power"))],
    event_bus: Annotated[EventBus | None, Depends(get_event_bus)],
    start_on_last_commit: bool = False,
) -> dict:
    from app.modules.operations.domain.enums import OperationType

    _require_server_key_action(_current_user, "restart")
    return await _send_tracked_power_command(
        event_bus,
        op_type=OperationType.RESTART_SERVER.value,
        server_id=server_id,
        actor_id=_power_actor_id(_current_user),
        timeout_seconds=1800,
        command=RestartServerCommand(
            server_id=server_id, start_on_last_commit=start_on_last_commit
        ),
        command_bus=command_bus,
    )


@router.post("/{server_id}/retry-provisioning", response_model=dict)
async def retry_provisioning(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.settings"))],
) -> dict:
    result = await command_bus.send(RetryProvisioningCommand(server_id=server_id))
    return check_command_result(result)


@router.get("/{server_id}/console", response_model=ConsoleResponse)
async def get_server_console(
    server_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    runtime_service: Annotated[Any, Depends(get_branch_runtime_service)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.console.view"))],
    tail: int = Query(default=100, ge=1, le=10000),
    since_start: bool = False,
    branch: str | None = Query(default=None),
) -> ConsoleResponse:
    if branch and branch.strip() and branch.strip() != "main":
        server = await query_bus.ask(GetServerQuery(server_id=server_id))
        if server is None:
            raise HTTPException(status_code=404, detail="Server not found")
        if getattr(server, "mode", "simple") == "advanced":
            payload = await runtime_service.get_branch_console_logs(
                server_id, branch.strip(), tail=None if since_start else tail
            )
            return ConsoleResponse(server_id=server_id, lines=payload.get("lines", []))
    result = await query_bus.ask(
        GetServerConsoleQuery(server_id=server_id, tail=tail, since_start=since_start)
    )
    return ConsoleResponse(server_id=result.server_id, lines=result.lines)


@router.get("/{server_id}/crash-reports", response_model=list[CrashReportSummaryResponse])
async def get_server_crash_reports(
    server_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.files.logs"))],
    limit: int = Query(default=5, ge=1, le=50),
) -> list[CrashReportSummaryResponse]:
    summaries = await query_bus.ask(
        GetServerCrashReportsQuery(server_id=server_id, limit=limit)
    )
    return [
        CrashReportSummaryResponse(
            filename=s.filename,
            timestamp=s.timestamp,
            failure_code=s.failure_code,
            blamed_mod=s.blamed_mod,
            stack_trace_snippet=s.stack_trace_snippet,
            suggested_remediation=s.suggested_remediation,
            raw_content=s.raw_content,
        )
        for s in summaries
    ]


@router.get("/{server_id}/runtime", response_model=RuntimeDiagnosticsResponse)
async def get_server_runtime_diagnostics(
    server_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
    branch: str | None = None,
) -> RuntimeDiagnosticsResponse:
    result = await query_bus.ask(
        GetServerRuntimeDiagnosticsQuery(server_id=server_id, branch=branch)
    )
    return RuntimeDiagnosticsResponse(**result.data)


class _SendConsoleCommandImpl:
    """Executes a server console command via the provider layer."""

    def __init__(self, event_bus) -> None:
        self._event_bus = event_bus

    async def handle(self, server_id: str, command: str) -> CommandResult:
        from app.modules.server.domain.aggregate import ServerStatus
        from app.modules.server.infrastructure.providers import provider_factory
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.shared.value_objects import ServerId

        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            server = await repo.get(ServerId(server_id))
            if (
                not server.runtime
                or not server.runtime.external_id
                or server.status not in (ServerStatus.RUNNING, ServerStatus.STARTING)
            ):
                return CommandResult(
                    success=False,
                    error="Server not running",
                    error_code="SERVER_NOT_RUNNING",
                )
            from app.modules.server.domain.value_objects import (
                build_server_handle,
                default_provider_for_platform,
            )

            provider_name = server.runtime.provider or default_provider_for_platform()
            server_dir = (
                server.deployment.server_directory() if server.deployment else None
            )
            handle = build_server_handle(server, provider_name, server_dir=server_dir)
            provider = provider_factory.get(provider_name)

        output = await provider.execute_command(handle, command)
        return CommandResult(
            success=True,
            data={
                "server_id": server_id,
                "command": command,
                "output": output or "",
            },
        )


@router.post("/{server_id}/command", response_model=dict)
async def send_server_command(
    server_id: str,
    body: CommandRequest,
    _command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    runtime_service: Annotated[Any, Depends(get_branch_runtime_service)],
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.console"))],
    branch: str | None = Query(default=None),
) -> dict:
    if branch and branch.strip() and branch.strip() != "main":
        server = await query_bus.ask(GetServerQuery(server_id=server_id))
        if server is None:
            raise HTTPException(status_code=404, detail="Server not found")
        if getattr(server, "mode", "simple") == "advanced":
            return await runtime_service.send_branch_console_command(
                server_id, branch.strip(), body.command
            )
    impl = _SendConsoleCommandImpl(event_bus)
    result = await impl.handle(server_id=server_id, command=body.command)
    return check_command_result(result)


@router.get("/runtime/ownership", response_model=RuntimeOwnershipResponse)
async def get_runtime_ownership(
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:read"))],
) -> RuntimeOwnershipResponse:
    from app.modules.server.application.runtime_ownership import RuntimeOwnershipManager
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        manager = RuntimeOwnershipManager(repo)
        snapshot = await manager.discover_all()

    return RuntimeOwnershipResponse(
        timestamp=snapshot.timestamp,
        active_servers=snapshot.active_servers,
        orphan_tmux=[
            {"resource_type": r.resource_type, "identifier": r.identifier, "pid": r.pid}
            for r in snapshot.orphan_tmux
        ],
        orphan_processes=[
            {"resource_type": r.resource_type, "identifier": r.identifier, "pid": r.pid}
            for r in snapshot.orphan_processes
        ],
        stale_db_records=snapshot.stale_db_records,
        conflicts=[
            {"reason": c.reason.value, "detail": c.detail, "auto_resolvable": c.auto_resolvable}
            for c in snapshot.conflicts
        ],
        localhost_owner=snapshot.localhost_owner,
        total_orphans=snapshot.total_orphans,
    )


@router.post("/runtime/ownership/claim", response_model=ClaimLocalhostResponse)
async def claim_runtime_ownership(
    server_id: str,
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
) -> ClaimLocalhostResponse:
    from app.modules.server.application.runtime_ownership import RuntimeOwnershipManager
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        manager = RuntimeOwnershipManager(repo)
        result = await manager.claim_localhost(server_id)

    return ClaimLocalhostResponse(
        success=result.success,
        actions=result.actions,
        conflicts_resolved=result.conflicts_resolved,
    )


@router.get("/{server_id}/runtime/validate", response_model=ValidationChainResponse)
async def validate_server_runtime(
    server_id: str,
    _current_user: Annotated[dict, Depends(require_server_permission("server.{id}.view"))],
) -> ValidationChainResponse:
    from app.modules.server.application.runtime_ownership import RuntimeOwnershipManager
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        manager = RuntimeOwnershipManager(repo)
        result = await manager.validate_runtime(server_id)

    return ValidationChainResponse(
        server_id=result.server_id,
        healthy=result.healthy,
        chain=result.chain,
    )


@router.post("/reconcile", response_model=dict)
async def reconcile_runtimes(
    body: Annotated[ReconcileRequest, Body(default_factory=ReconcileRequest)],
    _command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    _event_bus: Annotated[EventBus, Depends(get_event_bus)],
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
) -> dict:
    from app.modules.server.application.runtime_reconciliation import (
        reconcile_all_runtimes,
        reconcile_orphans,
    )
    from app.modules.server.infrastructure.repository import SQLServerRepository
    from app.modules.versioning.infrastructure.branch_runtime_service import (
        reconcile_stale_branch_runtimes,
    )

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        outcomes = await reconcile_all_runtimes(repo)
        healed_branch_ids = await reconcile_stale_branch_runtimes(session)
        orphan_actions = await reconcile_orphans(repo, scope=body.scope)  # type: ignore[arg-type]
        await session.commit()

    return {
        "total_checked": len(outcomes),
        "repaired": sum(1 for o in outcomes if o.repaired),
        "reconciled_branch_runtimes": len(healed_branch_ids),
        "details": [
            {
                "server_id": o.server_id,
                "server_name": o.server_name,
                "repaired": o.repaired,
                "actions": o.actions,
                "error": o.error,
            }
            for o in outcomes
        ],
        "orphans_cleaned": len(orphan_actions),
    }


@router.post("/refresh", response_model=ReconciliationResultResponse)
async def refresh_servers(
    _current_user: Annotated[dict, Depends(require_admin_or_owner("server:write"))],
    dry_run: bool = Query(default=False, description="Preview changes without applying them"),
) -> ReconciliationResultResponse:
    from app.modules.server.application.services.filesystem_reconciliation import (
        FilesystemReconciliationService,
    )
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        service = FilesystemReconciliationService(repo)
        result = await service.reconcile(dry_run=dry_run)
        if not dry_run:
            await session.commit()

    return ReconciliationResultResponse(
        imported=result.imported,
        updated=result.updated,
        deleted=result.deleted,
        missing=result.missing,
        broken=result.broken,
        unchanged=result.unchanged,
        ignored=result.ignored,
        invalid_identity=result.invalid_identity,
        errors=result.errors,
        identity_written=result.identity_written,
        total_imported=result.total_imported,
        total_updated=result.total_updated,
        total_deleted=result.total_deleted,
        total_missing=result.total_missing,
        total_broken=result.total_broken,
        total_unchanged=result.total_unchanged,
        total_ignored=result.total_ignored,
        total_invalid_identity=result.total_invalid_identity,
        total_errors=result.total_errors,
        total_dirs_found=result.total_dirs_found,
        total_minecraft_dirs=result.total_minecraft_dirs,
        started_at=result.started_at,
        finished_at=result.finished_at,
        duration_ms=result.duration_ms,
        dry_run=dry_run,
    )
