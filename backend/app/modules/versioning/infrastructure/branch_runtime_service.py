from __future__ import annotations

import asyncio
import contextlib
import datetime as _dt
import hashlib
import inspect
import json
import logging
import os
import re
import shlex
import shutil
import sys
import uuid
import weakref
from collections.abc import Awaitable, Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from functools import wraps
from pathlib import Path
from typing import Any

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.container_hardening import (
    data_mount_args,
    hardening_args,
    prepare_data_ownership,
    resolve_non_root_user,
    validate_data_only_mounts,
    validate_docker_image,
    validate_network_mode,
)
from app.core.event_bus import EventBus
from app.core.exceptions import (
    InfrastructureError,
    NotFoundError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, check_not_symlink_or_reparse
from app.modules.monitoring.infrastructure.rcon_client import (
    AsyncRCONClient,
    PersistentRCONClient,
    RCONDeliveryUnknownError,
)
from app.modules.server.application.lifecycle_lock import get_lifecycle_lease_manager
from app.modules.server.application.services.jar_service import generate_rcon_password
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.docker import (
    build_docker_server_cmd,
    resolve_docker_image,
    resolve_docker_network,
    resolve_host_mount_path,
)
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.mode_guard import ensure_versioning_allowed
from app.modules.versioning.application.scheduling.admission import (
    RuntimeAdmissionScheduler,
)
from app.modules.versioning.domain.events import BranchRuntimeStoppedEvent
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
from app.modules.versioning.infrastructure.clean_export import (
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.data_templates import DataTemplateService
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerDataTemplateModel,
    ServerDynamicClassCModel,
    ServerRuntimeModel,
)
from app.modules.versioning.infrastructure.port_allocator import release_port_set
from app.modules.versioning.infrastructure.runtime_adapters import require_docker_provider
from app.modules.versioning.infrastructure.server_secret_vault import ServerSecretVault

try:
    from app.core.persistence.db import database
except Exception:  # pragma: no cover
    database = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)
_BRANCH_RUNTIME_SERVICES: weakref.WeakSet[BranchRuntimeService] = weakref.WeakSet()


async def close_cached_branch_rcon_clients(
    *,
    runtime_id: str | None = None,
    server_id: str | None = None,
) -> None:
    """Close cached branch RCON clients across live BranchRuntimeService instances."""
    services: list[Any] = list(_BRANCH_RUNTIME_SERVICES)
    versioning_mod = sys.modules.get("app.api.v1.routers.versioning")
    singleton = (
        getattr(versioning_mod, "_branch_runtime_service", None)
        if versioning_mod is not None
        else None
    )
    if singleton is not None and all(svc is not singleton for svc in services):
        services.append(singleton)
    for service in services:
        if runtime_id is not None:
            creds = getattr(service, "_rcon_credentials", None)
            if isinstance(creds, dict):
                creds.pop(runtime_id, None)
            close_fn = getattr(service, "_close_rcon_client", None)
            if close_fn is not None:
                with contextlib.suppress(Exception):
                    await close_fn(runtime_id)
        elif server_id is not None:
            close_srv = getattr(service, "close_for_server", None)
            if close_srv is not None:
                with contextlib.suppress(Exception):
                    await close_srv(server_id)

_ACTIVE_BRANCH_RECONCILE_STATUSES = ("starting", "running", "stopping")
_PROVISIONED_BRANCH_STATUSES = ("starting", "running", "stopped", "crashed")
_RESUMABLE_BRANCH_STATUSES = ("stopped", "crashed")
_DOCKER_INSPECT_TIMEOUT_SECONDS = 2.5
_DOCKER_INSPECT_FORMAT = (
    "{{.State.Running}}|{{.State.ExitCode}}|{{.State.OOMKilled}}|"
    "{{.State.Status}}|{{.State.FinishedAt}}"
)


async def _default_reconcile_docker_runner(args: list[str]) -> tuple[int, str]:
    """Run a short-bounded docker command for liveness checks; raises on missing CLI / timeout."""
    if shutil.which("docker") is None:
        raise FileNotFoundError("docker CLI not found")
    proc = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=_DOCKER_INSPECT_TIMEOUT_SECONDS
        )
    except TimeoutError:
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        raise
    out = (stdout + stderr).decode("utf-8", errors="replace").strip()
    return proc.returncode or 0, out


def _parse_docker_inspect_liveness(
    rc: int, out: str
) -> tuple[bool, str | None, int | None, bool]:
    """Interpret `docker inspect -f {{.State.Running}}|{{.State.ExitCode}}|{{.State.OOMKilled}}`.

    Returns ``(confirmed_dead, new_status, exit_code, oom_killed)``.
    Only classifies a container as dead when Docker positively reports
    ``State.Running == false`` or a ``no such`` / ``not found`` error; any
    daemon-unreachable or ambiguous output fails safe (``confirmed_dead=False``).
    """
    if rc == 0:
        first_line = next((ln.strip() for ln in str(out).splitlines() if ln.strip()), "")
        if not first_line:
            return False, None, None, False
        parts = [p.strip() for p in first_line.split("|")]
        running_token = parts[0].lower()
        if running_token == "true":
            return False, None, None, False
        if running_token == "false":
            if len(parts) >= 4 and parts[3] not in ("exited", "dead"):
                return False, None, None, False
            exit_code: int | None = None
            if len(parts) >= 2 and parts[1]:
                with contextlib.suppress(ValueError):
                    exit_code = int(parts[1])
            oom_killed = (parts[2].lower() == "true") if len(parts) >= 3 else False
            new_status = "stopped" if exit_code == 0 else "crashed"
            return True, new_status, exit_code, oom_killed
        return False, None, None, False

    lower_out = str(out).lower()
    if "no such container" in lower_out or "no such object" in lower_out:
        return True, "crashed", None, False
    return False, None, None, False


def _jvm_args_digest(content: str) -> str:
    """Deterministic digest of JVM argument lines; empty when no content."""
    cleaned = str(content or "").strip()
    if not cleaned:
        return ""
    return hashlib.sha256(cleaned.encode("utf-8")).hexdigest()


def _desired_branch_jvm_lines(
    *,
    eff_jvm_str: Any,
    memory_min_mb: int,
    memory_max_mb: int,
    cpu_cores: int,
) -> list[str]:
    """Build the exact ``user_jvm_args.txt`` lines for a branch resume/create."""
    jvm_lines: list[str] = []
    raw_jvm = str(eff_jvm_str or "").strip()
    if "-Xms" not in raw_jvm:
        jvm_lines.append(f"-Xms{memory_min_mb}M")
    if "-Xmx" not in raw_jvm:
        jvm_lines.append(f"-Xmx{memory_max_mb}M")
    if cpu_cores > 0 and "-XX:ActiveProcessorCount" not in raw_jvm:
        jvm_lines.append(f"-XX:ActiveProcessorCount={cpu_cores}")
    if raw_jvm:
        jvm_lines.append(raw_jvm)
    return jvm_lines


async def _check_branch_boot_ready(
    docker_runner: Callable[[list[str]], Awaitable[tuple[int, str]]],
    target: str,
    fallback_started_at: Any = None,
) -> bool:
    """Return True only when current-boot logs show genuine boot readiness.

    Shared by proactive reconciliation and on-demand status reads so both use
    the same Docker ``StartedAt`` cutoff and boot-done evidence.
    """
    try:
        from app.modules.server.infrastructure.signal_detection import (
            filter_lines_since,
            format_rfc3339_utc,
            matches_boot_done_regex,
            parse_rfc3339_timestamp,
        )

        started_dt: _dt.datetime | None = None
        rc_st, out_st = await docker_runner(
            ["inspect", "-f", "{{.State.StartedAt}}", target]
        )
        if rc_st == 0 and out_st:
            started_dt = parse_rfc3339_timestamp(str(out_st).strip())
        if started_dt is None and isinstance(fallback_started_at, _dt.datetime):
            started_dt = (
                fallback_started_at.astimezone(_dt.UTC)
                if fallback_started_at.tzinfo is not None
                else fallback_started_at.replace(tzinfo=_dt.UTC)
            )

        if started_dt is not None:
            log_cmd = [
                "logs",
                "--timestamps",
                "--since",
                format_rfc3339_utc(started_dt),
                "--tail",
                "200",
                target,
            ]
        else:
            log_cmd = ["logs", "--tail", "200", target]

        rc_log, out_log = await docker_runner(log_cmd)
        filtered_log_lines = (
            filter_lines_since(str(out_log), started_dt)
            if rc_log == 0 and out_log
            else []
        )
        return bool(filtered_log_lines and matches_boot_done_regex(filtered_log_lines))
    except Exception:
        return False


def _as_utc(value: Any) -> _dt.datetime | None:
    if not isinstance(value, _dt.datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=_dt.UTC)
    return value.astimezone(_dt.UTC)


async def reconcile_branch_exits(
    event_bus: EventBus | None, *, runtime_id: str | None = None
) -> list[str]:
    from app.core.persistence.unit_of_work import UnitOfWork

    events: list[BranchRuntimeStoppedEvent] = []
    async with UnitOfWork(event_bus) as uow:
        healed = await reconcile_stale_branch_runtimes(
            uow.session, runtime_id=runtime_id, event_bus=event_bus, stopped_events=events,
            require_container_id=runtime_id is not None,
        )
        for event in events:
            uow.add_event(event)
    return healed


async def reconcile_stale_branch_runtimes(
    db: AsyncSession | AsyncConnection,
    *,
    server_id: str | None = None,
    docker_runner: Callable[[list[str]], Awaitable[tuple[int, str]]] | None = None,
    grace_seconds: float = 120.0,
    require_container_id: bool = False,
    runtime_id: str | None = None,
    event_bus: EventBus | None = None,
    stopped_events: list[BranchRuntimeStoppedEvent] | None = None,
    branch_service: GitBranchService | None = None,
    server_roots: Mapping[str, str | os.PathLike[str]] | None = None,
) -> list[str]:
    """Reconcile branch runtimes against live Docker state.

    Reaps dead/missing containers and promotes live ``starting`` runtimes to
    ``running`` once current-boot logs prove readiness.

    Transaction-safe: NEVER calls ``commit()``. Calls ``flush()`` only when ``db``
    is an ``AsyncSession`` and rows were updated. Callers owning a standalone
    session should commit when the returned healed runtime ID list is non-empty.
    """
    rt_tbl = ServerRuntimeModel.__table__
    stmt = select(
        rt_tbl.c.id,
        rt_tbl.c.server_id,
        rt_tbl.c.branch_name,
        rt_tbl.c.status,
        rt_tbl.c.container_id,
        rt_tbl.c.started_at,
        rt_tbl.c.created_at,
        rt_tbl.c.port_set_json,
    ).where(
        rt_tbl.c.status.in_(_ACTIVE_BRANCH_RECONCILE_STATUSES),
        rt_tbl.c.branch_name.is_not(None),
        rt_tbl.c.branch_name != "main",
    )
    if server_id is not None:
        stmt = stmt.where(rt_tbl.c.server_id == server_id)
    if runtime_id is not None:
        stmt = stmt.where(rt_tbl.c.id == runtime_id)
    if require_container_id:
        stmt = stmt.where(
            rt_tbl.c.container_id.is_not(None),
            rt_tbl.c.container_id != "",
        )

    candidates = [dict(r) for r in (await db.execute(stmt)).mappings().all()]
    if not candidates:
        return []

    runner = docker_runner or _default_reconcile_docker_runner
    now = _dt.datetime.now(_dt.UTC)
    dead_rows: list[tuple[dict[str, Any], str, int | None, bool]] = []
    live_starting_rows: list[tuple[dict[str, Any], str]] = []

    for row in candidates:
        raw_cid = str(row.get("container_id") or "").strip()
        if require_container_id and not raw_cid:
            continue

        sid = str(row["server_id"])
        if row.get("status") == "starting" and sid in _branch_starts:
            # A branch start/resume is actively in-flight for this server;
            # never reap its container while `docker start` is still executing.
            continue

        if not raw_cid and row.get("status") == "starting":
            started_at = _as_utc(row.get("started_at") or row.get("created_at"))
            if started_at is not None:
                if (now - started_at).total_seconds() < grace_seconds:
                    # In-flight export/create — do not reap live starting runtime.
                    continue

        bname = str(row.get("branch_name") or "").strip()
        rid = str(row["id"])
        target = raw_cid or (build_branch_container_name(sid, bname, rid) if bname else "")
        if not target:
            dead_rows.append((row, "crashed", None, False))
            continue

        try:
            rc, out = await asyncio.wait_for(
                runner(["inspect", "-f", _DOCKER_INSPECT_FORMAT, target]),
                timeout=_DOCKER_INSPECT_TIMEOUT_SECONDS,
            )
        except Exception:
            # Fail safe: missing CLI, timeout, or unreachable daemon never reaps.
            continue

        confirmed_dead, new_status, exit_code, oom_killed = _parse_docker_inspect_liveness(
            rc, out
        )
        if confirmed_dead and new_status is not None:
            fields = out.strip().split("|")
            if rc == 0 and len(fields) >= 5:
                from app.modules.server.infrastructure.signal_detection import (
                    parse_rfc3339_timestamp,
                )

                finished_at = parse_rfc3339_timestamp(fields[4])
                row["finished_at"] = finished_at
                row_started_at = _as_utc(row.get("started_at"))
                if (
                    row.get("status") == "starting"
                    and finished_at is not None
                    and row_started_at is not None
                    and _as_utc(finished_at) is not None
                    and _as_utc(finished_at) < row_started_at
                ):
                    # Container's FinishedAt predates the current start/resume attempt:
                    # docker inspect observed the previous boot's exit before `docker start` ran.
                    continue
                if stopped_events is not None:
                    with contextlib.suppress(TimeoutError, OSError):
                        rc_logs, logs = await asyncio.wait_for(
                            runner(["logs", "--tail", "200", target]),
                            timeout=_DOCKER_INSPECT_TIMEOUT_SECONDS,
                        )
                        if rc_logs == 0:
                            row["last_log_lines"] = logs.splitlines()
                if row["status"] != "stopping" or oom_killed:
                    new_status = "crashed"
            dead_rows.append((row, new_status, exit_code, oom_killed))
        elif runtime_id is None and str(row.get("status") or "") == "starting":
            live_starting_rows.append((row, target))

    # Detach before flushing runtime updates: provider cleanup uses its own transaction.
    for row, *_ in dead_rows:
        branch = str(row.get("branch_name") or "").strip()
        if branch and branch != "main":
            if event_bus is not None:
                await _teardown_branch_exposure_best_effort(
                    str(row["server_id"]), branch, event_bus=event_bus
                )
            else:
                await _teardown_branch_exposure_best_effort(str(row["server_id"]), branch)

    healed_rows: list[dict[str, Any]] = []
    healed_ids: list[str] = []
    br_tbl = ServerBranchModel.__table__

    if isinstance(db, AsyncSession):
        for row, new_status, exit_code, oom_killed in dead_rows:
            rid = str(row["id"])
            sid = str(row["server_id"])
            bname = str(row.get("branch_name") or "").strip()

            db_rt = await db.get(ServerRuntimeModel, rid)
            if db_rt is None or db_rt.status not in _ACTIVE_BRANCH_RECONCILE_STATUSES:
                continue
            # Guard against a concurrent restart/resume that happened while we were
            # inspecting Docker or awaiting exposure teardown: never clobber a newer boot.
            db_started = _as_utc(db_rt.started_at)
            row_started = _as_utc(row.get("started_at"))
            fin_utc = _as_utc(row.get("finished_at"))
            if db_started is not None and row_started is not None and db_started > row_started:
                continue
            if db_started is not None and fin_utc is not None and fin_utc < db_started:
                continue
            db_rt.status = new_status
            db_rt.stopped_at = row.get("finished_at") or now
            db_rt.exit_code = exit_code
            db_rt.oom_killed = oom_killed
            healed_rows.append(row)
            healed_ids.append(rid)

            if bname:
                br_res = await db.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == sid,
                        ServerBranchModel.name == bname,
                    )
                )
                br_row = br_res.scalars().first()
                if br_row is not None and (
                    br_row.active_runtime_id == rid
                    or (
                        br_row.active_runtime_id is None
                        and br_row.runtime_status in _ACTIVE_BRANCH_RECONCILE_STATUSES
                    )
                ):
                    br_row.runtime_status = new_status
                    if br_row.active_runtime_id == rid:
                        br_row.active_runtime_id = None
        if healed_ids:
            await db.flush()
    else:
        for row, new_status, exit_code, oom_killed in dead_rows:
            rid = str(row["id"])
            sid = str(row["server_id"])
            bname = str(row.get("branch_name") or "").strip()

            upd_where = [
                rt_tbl.c.id == rid,
                rt_tbl.c.status.in_(_ACTIVE_BRANCH_RECONCILE_STATUSES),
            ]
            if row.get("started_at") is not None:
                upd_where.append(rt_tbl.c.started_at == row["started_at"])
            res = await db.execute(
                rt_tbl.update()
                .where(*upd_where)
                .values(
                    status=new_status,
                    stopped_at=row.get("finished_at") or now,
                    exit_code=exit_code,
                    oom_killed=oom_killed,
                )
            )
            if not (res.rowcount or 0):
                continue
            healed_rows.append(row)
            healed_ids.append(rid)

            if bname:
                await db.execute(
                    br_tbl.update()
                    .where(
                        br_tbl.c.server_id == sid,
                        br_tbl.c.name == bname,
                        (br_tbl.c.active_runtime_id == rid)
                        | (
                            br_tbl.c.active_runtime_id.is_(None)
                            & br_tbl.c.runtime_status.in_(_ACTIVE_BRANCH_RECONCILE_STATUSES)
                        ),
                    )
                    .values(
                        runtime_status=new_status,
                        active_runtime_id=case(
                            (br_tbl.c.active_runtime_id == rid, None),
                            else_=br_tbl.c.active_runtime_id,
                        ),
                    )
                )

    # Promote live "starting" runtimes whose current-boot logs prove readiness.
    # This is the proactive path used at startup, by the periodic lifecycle
    # loop, and by status readers, so convergence does not depend on one GET.
    promoted_ids: list[str] = []
    dead_ids = {str(row["id"]) for row, _s, _c, _o in dead_rows}
    for row, target in live_starting_rows:
        rid = str(row["id"])
        if rid in dead_ids:
            continue
        sid = str(row["server_id"])
        bname = str(row.get("branch_name") or "").strip()
        fallback_started = row.get("started_at") or row.get("created_at")
        try:
            ready = await asyncio.wait_for(
                _check_branch_boot_ready(runner, target, fallback_started),
                timeout=_DOCKER_INSPECT_TIMEOUT_SECONDS * 4,
            )
        except Exception:
            ready = False
        if not ready:
            continue

        if isinstance(db, AsyncSession):
            db_rt = await db.get(ServerRuntimeModel, rid)
            if db_rt is None or db_rt.status != "starting":
                continue
            db_rt.status = "running"
            promoted_ids.append(rid)
            if bname:
                br_res = await db.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == sid,
                        ServerBranchModel.name == bname,
                    )
                )
                br_row = br_res.scalars().first()
                if br_row is not None and br_row.runtime_status == "starting":
                    br_row.runtime_status = "running"
        else:
            res = await db.execute(
                rt_tbl.update()
                .where(rt_tbl.c.id == rid, rt_tbl.c.status == "starting")
                .values(status="running")
            )
            if not (res.rowcount or 0):
                continue
            promoted_ids.append(rid)
            if bname:
                await db.execute(
                    br_tbl.update()
                    .where(
                        br_tbl.c.server_id == sid,
                        br_tbl.c.name == bname,
                        br_tbl.c.runtime_status == "starting",
                    )
                    .values(runtime_status="running")
                )
    if promoted_ids and isinstance(db, AsyncSession):
        await db.flush()

    if not healed_rows and not promoted_ids:
        return []

    resolved_roots: dict[str, str] = {}
    if server_roots:
        for k, v in server_roots.items():
            if v:
                resolved_roots[str(k)] = str(v)

    missing_root_sids = {
        str(r["server_id"]) for r in healed_rows if str(r["server_id"]) not in resolved_roots
    }
    if missing_root_sids:
        with contextlib.suppress(Exception):
            srv_tbl = ServerModel.__table__
            srv_rows = (
                await db.execute(
                    select(srv_tbl.c.id, srv_tbl.c.root_path).where(
                        srv_tbl.c.id.in_(missing_root_sids)
                    )
                )
            ).mappings().all()
            for srow in srv_rows:
                if srow.get("root_path"):
                    resolved_roots[str(srow["id"])] = str(srow["root_path"])

    resolved_branch_service = branch_service
    for row in healed_rows:
        raw_ps = row.get("port_set_json")
        if raw_ps:
            with contextlib.suppress(Exception):
                parsed = json.loads(raw_ps) if isinstance(raw_ps, str) else raw_ps
                if isinstance(parsed, dict):
                    release_port_set(HostPortSet.from_dict(parsed))

        bname = str(row.get("branch_name") or "").strip()
        sid = str(row["server_id"])
        root_path = resolved_roots.get(sid)
        if bname and root_path and Path(root_path).is_dir():
            with contextlib.suppress(Exception):
                if resolved_branch_service is None:
                    from app.core.config import ConfigFactory
                    from app.core.host_state import ensure_host_state_layout

                    resolved_branch_service = GitBranchService(
                        ensure_host_state_layout(ConfigFactory.global_settings())
                    )
                await asyncio.to_thread(
                    resolved_branch_service.unlock_worktree, sid, root_path, bname
                )

    for rid in healed_ids:
        await close_cached_branch_rcon_clients(runtime_id=rid)

    if stopped_events is not None:
        for row, _, exit_code, oom_killed in dead_rows:
            if str(row["id"]) in healed_ids:
                stopped_events.append(BranchRuntimeStoppedEvent(
                    server_id=str(row["server_id"]), branch_name=str(row["branch_name"]),
                    runtime_id=str(row["id"]), exit_code=exit_code, oom_killed=oom_killed,
                    last_log_lines=row.get("last_log_lines", []),
                    actor_type="system",
                ))
    return [*healed_ids, *promoted_ids]


def sanitize_branch_slug(branch_name: str) -> str:
    text = str(branch_name).lower()
    text = re.sub(r"[^a-z0-9-]+", "-", text)
    text = re.sub(r"-+", "-", text)
    text = text.strip("-")
    if not text:
        text = "branch"
    return text[:32]


def build_branch_container_name(server_id: str, branch_name: str, runtime_id: str) -> str:
    return (
        f"onx-branch-{str(server_id)[:8]}-"
        f"{sanitize_branch_slug(branch_name)}-"
        f"{str(runtime_id)[:8]}"
    )


_ARGFILE_LOADERS = frozenset({"forge", "neoforge", "quilt"})
_ARGFILE_UNIX_ARGS_PATTERNS = (
    "libraries/net/neoforged/neoforge/*/unix_args.txt",
    "libraries/net/minecraftforge/forge/*/unix_args.txt",
    "libraries/org/quiltmc/quilt-loader/*/unix_args.txt",
)


def _find_export_unix_args_relpath(export_root: Path) -> str | None:
    for pattern in _ARGFILE_UNIX_ARGS_PATTERNS:
        for match in sorted(export_root.glob(pattern)):
            try:
                if match.is_file() and not match.is_symlink() and match.stat().st_size > 0:
                    return match.relative_to(export_root).as_posix()
            except OSError:
                continue
    return None


def _lockfile_argfile_relpath(lockfile: Any, *, export_root: Any = None) -> str | None:
    """Resolve the argfile relpath for argfile loaders, with or without a LEC key."""
    if lockfile is None:
        return None
    lec = getattr(lockfile, "lec", None)
    if lec is not None:
        try:
            from app.modules.versioning.domain.lockfile import parse_lec_key
            from app.modules.versioning.infrastructure.clean_export import _unix_args_relpath

            parts = parse_lec_key(lec.key)
        except Exception:
            return None
        if parts.loader in _ARGFILE_LOADERS:
            return _unix_args_relpath(parts)
        return None
    loader = getattr(lockfile, "loader", None)
    loader_id = str(getattr(loader, "id", "") or "").lower()
    if loader_id not in _ARGFILE_LOADERS:
        return None
    if export_root is not None:
        discovered = _find_export_unix_args_relpath(Path(export_root))
        if discovered is not None:
            return discovered
    try:
        from app.modules.versioning.domain.lockfile import LecKeyParts
        from app.modules.versioning.infrastructure.clean_export import _unix_args_relpath

        parts = LecKeyParts(
            loader=loader_id,
            mc=str(getattr(lockfile, "mc", "") or ""),
            version=str(getattr(loader, "version", "") or ""),
        )
        return _unix_args_relpath(parts)
    except Exception:
        return None


def _argfile_launch_cmd(
    lockfile: Any,
    *,
    export_root: Any = None,
    require_present: bool = False,
) -> list[str] | None:
    relpath = _lockfile_argfile_relpath(lockfile, export_root=export_root)
    if relpath is None:
        return None
    if require_present and export_root is not None:
        candidate = Path(export_root) / relpath
        try:
            present = (
                candidate.is_file()
                and not candidate.is_symlink()
                and candidate.stat().st_size > 0
            )
        except OSError:
            present = False
        if not present:
            raise ValidationError(
                f"Argfile loader bootstrap '{relpath}' is missing from the "
                "branch export; the loader libraries were not staged",
                field="unix_args",
                details={"path": relpath[:256]},
            )
    return ["java", "@/data/user_jvm_args.txt", f"@/data/{relpath}", "nogui"]


def build_branch_docker_create_args(*args: Any, **kwargs: Any) -> list[str]:
    # Allow a leading mapping/instance to seed kwargs.
    if args:
        first = args[0]
        if isinstance(first, Mapping):
            merged = dict(first)
            merged.update(kwargs)
            kwargs = merged
            args = args[1:]
        elif hasattr(first, "__dict__") and not isinstance(first, (str, bytes)):
            merged = dict(getattr(first, "__dict__", {}))
            merged.update(kwargs)
            kwargs = merged
            args = args[1:]

    container_name = kwargs.get("container_name") or kwargs.get("name")
    image = kwargs.get("image")
    network = kwargs.get("network") or resolve_docker_network()
    port_set = kwargs.get("port_set")
    memory_max_mb = kwargs.get("memory_max_mb", kwargs.get("memory_max", 4096))
    cpu_cores = kwargs.get("cpu_cores", kwargs.get("cpus", 2))
    cpu_affinity = str(kwargs.get("cpu_affinity", "") or "")
    jvm_flags = kwargs.get("jvm_flags")
    export_root = kwargs.get("export_root", kwargs.get("export_path"))
    host_mount = kwargs.get("host_mount", kwargs.get("host_mount_path"))
    uid = kwargs.get("uid")
    gid = kwargs.get("gid")
    server_id = kwargs.get("server_id", "")
    branch_name = kwargs.get("branch_name", "")
    runtime_id = kwargs.get("runtime_id", "")
    commit_sha = kwargs.get("commit_sha", "")
    host_ip = kwargs.get("host_ip")
    cmd = kwargs.get("cmd", kwargs.get("command"))
    lockfile = kwargs.get("lockfile")
    startup_jar = kwargs.get("startup_jar", "server.jar")
    memory_min_mb = kwargs.get("memory_min_mb", min(1024, int(memory_max_mb or 4096)))
    secrets = kwargs.get("secrets")

    if image is None:
        image = "itzg/minecraft-server:latest"
    image = validate_docker_image(str(image))
    network = validate_network_mode(str(network))
    uid, gid = resolve_non_root_user(uid, gid)

    if host_mount is None and export_root is not None:
        host_mount = resolve_host_mount_path(str(export_root))

    # Determine cmd (argfile launch for forge/neoforge/quilt).
    if cmd is None:
        argfile_cmd = _argfile_launch_cmd(lockfile, export_root=export_root)
        if argfile_cmd is not None:
            cmd = argfile_cmd
        else:
            parsed_jvm_flags = (
                list(jvm_flags)
                if isinstance(jvm_flags, (list, tuple))
                else (
                    shlex.split(str(jvm_flags))
                    if isinstance(jvm_flags, str) and jvm_flags.strip()
                    else None
                )
            )
            cmd = build_docker_server_cmd(
                startup_jar=startup_jar,
                jvm_flags=parsed_jvm_flags,
                memory_min_mb=int(memory_min_mb),
                memory_max_mb=int(memory_max_mb),
                cpu_cores=int(cpu_cores),
                image=image,
                force_itzg_entrypoint=True,
            )

    out: list[str] = ["create", "--name", str(container_name), "--network", network]

    prefix = "com.onx-manager"
    try:
        from app.modules.server.infrastructure import identity as _id

        prefix = getattr(_id, "docker_label_prefix_new", prefix)
    except Exception:
        pass

    labels = [
        f"{prefix}.managed=true",
        f"{prefix}.role=branch-runtime",
        f"{prefix}.server_id={server_id}",
        f"{prefix}.branch_name={branch_name}",
        f"{prefix}.runtime_id={runtime_id}",
        f"{prefix}.commit_sha={commit_sha}",
    ]
    for lab in labels:
        out.extend(["--label", lab])

    if port_set is not None:
        for spec in port_set.to_docker_port_bindings(host_ip=host_ip):
            out.extend(["-p", spec])

    out.extend(
        [
            "--memory",
            f"{int(memory_max_mb) + 512}m",
            "--memory-swap",
            f"{int(memory_max_mb) + 512}m",
            "--cpus",
            str(cpu_cores),
        ]
    )
    if cpu_affinity:
        from app.modules.server.domain.value_objects import CpuAllocation

        CpuAllocation.validate(int(cpu_cores or 0), cpu_affinity)
        out.extend(["--cpuset-cpus", cpu_affinity])

    if export_root is not None:
        out.extend(data_mount_args(export_root, mount_source=host_mount))

    out.extend(hardening_args(uid, gid))

    # Safe env vars + non-root /tmp HOME/XDG defaults.
    branch_env: dict[str, str] = {}
    if secrets:
        for k, v in secrets.items():
            if str(k).upper() in {"PUID", "PGID"}:
                continue
            branch_env[str(k)] = str(v)
    if "itzg" in str(image).lower():
        branch_env.setdefault("EULA", "TRUE")
    from app.core.container_hardening import apply_non_root_tmp_env

    apply_non_root_tmp_env(branch_env)
    for k, v in branch_env.items():
        out.extend(["-e", f"{k}={v}"])

    out.append(image)
    out.extend(list(cmd or []))

    validate_data_only_mounts(out, image=image)
    return out


FORCE_UPGRADE_DISK_HEADROOM_FACTOR = 1.15
FORCE_UPGRADE_DISK_HEADROOM_FLOOR_BYTES = 256 * 1024 * 1024
DEFAULT_FORCE_UPGRADE_TIMEOUT_SECONDS = 1800
_WORLD_DIR_MARKERS = frozenset(
    {"level.dat", "region", "DIM-1", "DIM1", "dimensions", "entities", "poi"}
)


def measure_world_bytes(export_root: Path | str) -> int:
    """Measure total bytes across world/dimension directories inside *export_root*."""
    root = Path(export_root)
    if not root.is_dir():
        return 0
    total = 0
    with contextlib.suppress(OSError):
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            has_world_marker = False
            with contextlib.suppress(OSError):
                for marker in _WORLD_DIR_MARKERS:
                    if (entry / marker).exists():
                        has_world_marker = True
                        break
            if not has_world_marker:
                continue
            for dirpath, _dirnames, filenames in os.walk(entry, followlinks=False):
                for fname in filenames:
                    fpath = Path(dirpath) / fname
                    with contextlib.suppress(OSError):
                        if not fpath.is_symlink():
                            total += fpath.stat().st_size
    return total


def check_force_upgrade_disk_space(
    export_root: Path | str,
    *,
    disk_usage_fn: Callable[[Path | str], Any] = shutil.disk_usage,
) -> tuple[int, int, int]:
    """Verify target filesystem has >= ``world_bytes * 1.15 + 256 MiB`` free.

    Returns ``(world_bytes, required_bytes, free_bytes)`` on success; raises
    ``InfrastructureError`` before touching Docker if space is insufficient.
    """
    root = Path(export_root)
    world_bytes = measure_world_bytes(root)
    required_bytes = (
        int(world_bytes * FORCE_UPGRADE_DISK_HEADROOM_FACTOR)
        + FORCE_UPGRADE_DISK_HEADROOM_FLOOR_BYTES
    )
    usage = disk_usage_fn(root)
    free_bytes = int(usage.free)
    if free_bytes < required_bytes:
        mib = 1024 * 1024
        raise InfrastructureError(
            f"Insufficient free disk space for --forceUpgrade world rehearsal: "
            f"need {required_bytes // mib} MiB "
            f"(world {world_bytes // mib} MiB x 1.15 + 256 MiB), "
            f"only {free_bytes // mib} MiB available."
        )
    return world_bytes, required_bytes, free_bytes


def build_force_upgrade_cmd(
    *,
    lockfile: Any = None,
    startup_jar: str = "server.jar",
    jvm_flags: list[str] | str | None = None,
    memory_min_mb: int = 1024,
    memory_max_mb: int = 4096,
    cpu_cores: int = 2,
    image: str = "",
    export_root: Any = None,
) -> list[str]:
    """Build the one-shot converter server command with ``--forceUpgrade`` strictly after ``nogui``.

    Never places ``--forceUpgrade`` in ``user_jvm_args.txt`` or JVM flags.
    """
    argfile_cmd = _argfile_launch_cmd(
        lockfile,
        export_root=export_root,
        require_present=export_root is not None,
    )
    if argfile_cmd is not None:
        return [*argfile_cmd, "--forceUpgrade"]

    parsed_jvm_flags = (
        list(jvm_flags)
        if isinstance(jvm_flags, (list, tuple))
        else (
            shlex.split(str(jvm_flags))
            if isinstance(jvm_flags, str) and jvm_flags.strip()
            else None
        )
    )
    base_cmd = build_docker_server_cmd(
        startup_jar=startup_jar,
        jvm_flags=parsed_jvm_flags,
        memory_min_mb=int(memory_min_mb),
        memory_max_mb=int(memory_max_mb),
        cpu_cores=int(cpu_cores),
        image=image,
        force_itzg_entrypoint=False,
    )
    if "nogui" in base_cmd:
        idx = base_cmd.index("nogui")
        return [*base_cmd[: idx + 1], "--forceUpgrade", *base_cmd[idx + 1 :]]
    return [*base_cmd, "nogui", "--forceUpgrade"]


def build_force_upgrade_docker_create_args(
    *,
    container_name: str,
    image: str,
    network: str | None = None,
    memory_max_mb: int = 4096,
    cpu_cores: int = 2,
    cpu_affinity: str = "",
    export_root: Path | str,
    host_mount: str | None = None,
    uid: int | None = None,
    gid: int | None = None,
    server_id: str = "",
    branch_name: str = "",
    runtime_id: str = "",
    cmd: list[str],
    secrets: Mapping[str, str] | None = None,
) -> list[str]:
    """Build ``docker create`` arguments for a one-shot ``--forceUpgrade`` rehearsal container.

    Enforces: NO published ports, ``--restart=no``, hardened non-root, and ``/data``-only mount.
    """
    resolved_image = validate_docker_image(str(image))
    resolved_network = validate_network_mode(str(network or resolve_docker_network()))
    resolved_uid, resolved_gid = resolve_non_root_user(uid, gid)
    resolved_mount = (
        host_mount if host_mount is not None else resolve_host_mount_path(str(export_root))
    )

    out: list[str] = [
        "create",
        "--name",
        str(container_name),
        "--network",
        resolved_network,
        "--restart=no",
    ]

    prefix = "com.onx-manager"
    with contextlib.suppress(Exception):
        from app.modules.server.infrastructure import identity as _id

        prefix = getattr(_id, "docker_label_prefix_new", prefix)

    labels = [
        f"{prefix}.managed=true",
        f"{prefix}.role=force-upgrade-rehearsal",
        f"{prefix}.server_id={server_id}",
        f"{prefix}.branch_name={branch_name}",
        f"{prefix}.runtime_id={runtime_id}",
    ]
    for lab in labels:
        out.extend(["--label", lab])

    out.extend(
        [
            "--memory",
            f"{int(memory_max_mb) + 512}m",
            "--memory-swap",
            f"{int(memory_max_mb) + 512}m",
            "--cpus",
            str(cpu_cores),
        ]
    )
    if cpu_affinity:
        from app.modules.server.domain.value_objects import CpuAllocation

        CpuAllocation.validate(int(cpu_cores or 0), cpu_affinity)
        out.extend(["--cpuset-cpus", cpu_affinity])

    out.extend(data_mount_args(export_root, mount_source=resolved_mount))
    out.extend(hardening_args(resolved_uid, resolved_gid))

    env_map: dict[str, str] = {}
    if secrets:
        for k, v in secrets.items():
            if str(k).upper() in {"PUID", "PGID"}:
                continue
            env_map[str(k)] = str(v)
    if "itzg" in resolved_image.lower():
        env_map.setdefault("EULA", "TRUE")
    from app.core.container_hardening import apply_non_root_tmp_env

    apply_non_root_tmp_env(env_map)
    for k, v in env_map.items():
        out.extend(["-e", f"{k}={v}"])

    out.append(resolved_image)
    out.extend(list(cmd))

    validate_data_only_mounts(out, image=resolved_image)
    return out


@contextmanager
def _ephemeral_class_c_overlay(
    layout: HostStateLayout,
    server_id: str,
    runtime_id: str,
    class_c_service: ClassCSnapshotService | None,
) -> Any:
    if class_c_service is None:
        yield None
        return

    active = []
    try:
        active = class_c_service.repository.list_active(server_id)
    except Exception:
        try:
            active = class_c_service.list_active(server_id)
        except Exception:
            active = []
    if not active:
        yield None
        return

    latest = active[0]
    snapshot_id = getattr(latest, "snapshot_id", None)
    parent = layout.quarantine_dir(server_id)
    check_not_symlink_or_reparse(parent) if parent.exists() else None
    parent.mkdir(parents=True, exist_ok=True, mode=0o700) if not parent.exists() else None
    # ensure mode
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(parent, 0o700)

    staging_dir = parent / f".onx-class-c-overlay-{str(runtime_id)[:8]}-{uuid.uuid4().hex[:8]}"
    if os.name == "posix":
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(parent, flags)
        try:
            os.mkdir(staging_dir, 0o700)
            os.chmod(staging_dir, 0o700)
        finally:
            os.close(fd)
    else:
        staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        class_c_service.restore_snapshot(server_id, snapshot_id, staging_dir)
        import datetime as _dt

        completed_at = _dt.datetime.now(_dt.UTC).isoformat()
        marker = {
            "completed_at": completed_at,
            "snapshot_id": snapshot_id,
            "ephemeral": True,
        }
        marker_path = staging_dir / ".onx-complete.json"
        fd = os.open(
            marker_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            os.write(fd, json.dumps(marker).encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        yield staging_dir
    finally:
        # shred + delete
        if staging_dir.exists() and not staging_dir.is_symlink():
            for dirpath, _dirnames, filenames in os.walk(staging_dir, followlinks=False):
                for filename in filenames:
                    full = Path(dirpath) / filename
                    if full.is_symlink():
                        with contextlib.suppress(OSError):
                            full.unlink(missing_ok=True)
                        continue
                    if not full.is_file():
                        continue
                    try:
                        flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
                        f = os.open(full, flags)
                        try:
                            size = os.fstat(f).st_size
                            remaining = size
                            while remaining > 0:
                                chunk = min(1024 * 1024, remaining)
                                os.write(f, b"\x00" * chunk)
                                remaining -= chunk
                            os.fsync(f)
                        finally:
                            os.close(f)
                        with contextlib.suppress(OSError):
                            full.unlink(missing_ok=True)
                    except FileNotFoundError:
                        pass
                    except Exception:
                        with contextlib.suppress(OSError):
                            full.unlink(missing_ok=True)
            with contextlib.suppress(FileNotFoundError):
                shutil.rmtree(staging_dir, ignore_errors=False)
        elif staging_dir.is_symlink():
            with contextlib.suppress(OSError):
                staging_dir.unlink(missing_ok=True)


def _needs_fresh_export_for_stopped_runtime(
    export_root: Path | None,
    *,
    lockfile: Any,
) -> bool:
    """Return True when a stopped branch container's export is stale and must be re-exported."""
    if export_root is None or not export_root.is_dir():
        return True
    if lockfile is not None:
        export_lockfile_path = export_root / "onx-jars.lock.json"
        if export_lockfile_path.is_file() and not export_lockfile_path.is_symlink():
            try:
                from app.modules.versioning.domain.lockfile import parse_lockfile

                exported_lf = parse_lockfile(export_lockfile_path.read_bytes())
                if exported_lf.mc != getattr(lockfile, "mc", None):
                    return True
                exp_loader = getattr(exported_lf, "loader", None)
                cur_loader = getattr(lockfile, "loader", None)
                if (
                    getattr(exp_loader, "id", None) != getattr(cur_loader, "id", None)
                    or getattr(exp_loader, "version", None)
                    != getattr(cur_loader, "version", None)
                ):
                    return True
                exp_lec = getattr(getattr(exported_lf, "lec", None), "key", None)
                cur_lec = getattr(getattr(lockfile, "lec", None), "key", None)
                if exp_lec != cur_lec:
                    return True
            except Exception:
                return True
    return False


def _destroy_export_root(server_root: Path | str, export_path: Path | str) -> None:
    server_root = Path(server_root)
    export_path = Path(export_path)
    if export_path.is_symlink():
        raise ValidationError("Export path must not be a symlink", field="export_path")
    exports_root = server_root / ".onx" / "branch-exports"
    worktrees_root = server_root / ".onx" / "worktrees"
    # containment checks (lexical)
    try:
        export_norm = os.path.normpath(os.path.abspath(export_path))
        exports_norm = os.path.normpath(os.path.abspath(exports_root))
        common = os.path.commonpath([export_norm, exports_norm])
    except ValueError as exc:
        raise ValidationError("Export path containment check failed", field="export_path") from exc
    if common != exports_norm or export_norm == exports_norm:
        raise ValidationError("Export path must be inside branch-exports", field="export_path")
    pass
    if export_norm == os.path.normpath(os.path.abspath(server_root)):
        raise ValidationError("Export path must not be server root", field="export_path")
    try:
        wt_norm = os.path.normpath(os.path.abspath(worktrees_root))
        common_wt = os.path.commonpath([export_norm, wt_norm])
        if common_wt == wt_norm:
            raise ValidationError("Export path must not be inside worktrees", field="export_path")
    except ValueError:
        pass
    if not export_path.exists():
        return
    shutil.rmtree(export_path, ignore_errors=False)


@dataclass
class BranchStartRequest:
    server_id: str
    server_root: str | os.PathLike[str]
    branch_name: str
    server_type: str = ""
    minecraft_version: str = ""
    server_provider: str = "docker"
    server_mode: str = "advanced"
    commit_sha: str | None = None
    data_template_id: str | None = None
    allow_public_test_join: bool = False
    port_set: HostPortSet | None = None
    include_query: bool = False
    plugin_port_names: tuple[str, ...] = ()
    requested_memory_mb: int | None = None
    requested_memory_min_mb: int | None = None
    default_memory_mb: int | None = None
    default_cpu_cores: int | None = None
    requested_cpu_cores: int | None = None
    cpu_affinity: str = ""
    max_concurrent_branch_runs: int | None = None
    jvm_args: str = ""
    startup_jar: str = "server.jar"
    image: str | None = None
    host_ip: str | None = None
    uid: int | None = None
    gid: int | None = None
    check_os_ports: bool = True
    lockfile: Any = None
    secrets: Mapping[str, str] | None = None
    force_upgrade_world: bool = False
    force_upgrade_timeout_seconds: int = DEFAULT_FORCE_UPGRADE_TIMEOUT_SECONDS
    force_upgrade_poll_interval: float = 2.0
    on_log: Callable[[str], Any] | None = None


@dataclass
class BranchStartResult:
    runtime_id: str
    server_id: str
    branch_name: str
    commit_sha: str
    container_name: str
    container_id: str
    port_set: HostPortSet | None
    export_path: str
    data_template_id: str | None
    allow_public_test_join: bool
    memory_max_mb: int
    cpu_cores: int
    uncommitted_changes_warning: bool = False
    world_rehearsal_status: str | None = None


@dataclass
class BranchStopResult:
    runtime_id: str
    server_id: str
    branch_name: str
    saved_template: Any = None
    exit_code: int | None = None
    oom_killed: bool = False


@dataclass
class BranchDestroyResult:
    runtime_id: str
    server_id: str
    branch_name: str
    container_name: str
    released_ports: bool = True


def read_branch_rcon_password(runtime: ServerRuntimeModel) -> str:
    from app.core.safe_paths import open_safe_path_fd

    if not runtime.export_path:
        return ""
    try:
        fd = open_safe_path_fd(
            str(runtime.export_path), "server.properties",
            flags=os.O_RDONLY | getattr(os, "O_NONBLOCK", 0),
        )
        with os.fdopen(fd, "rb") as stream:
            data = stream.read(1024 * 1024)
        for line in data.decode("utf-8", errors="replace").splitlines():
            if line.strip().startswith("rcon.password="):
                return line.split("=", 1)[1].strip()
    except (OSError, ValueError):
        return ""
    return ""


async def _teardown_branch_exposure_best_effort(
    server_id: str, branch_name: str, event_bus: EventBus | None = None
) -> None:
    """Stop any branch-scoped tunnel or UPnP mapping on container stop/destroy."""
    with contextlib.suppress(Exception):
        from app.modules.exposure.application.commands import teardown_branch_exposure

        await teardown_branch_exposure(server_id, branch_name, event_bus=event_bus)


@dataclass
class SaveTemplateResult:
    template_id: str
    server_id: str
    name: str
    storage_path: str
    source_branch_name: str
    source_commit_sha: str | None
    file_count: int | None = None
    total_bytes: int | None = None


class _BranchContainerStateAdapter:
    def __init__(self, docker_runner: Callable | None, container_name: str) -> None:
        self._runner = docker_runner
        self._name = container_name

    def is_running(self) -> Any:
        async def _check() -> bool:
            if self._runner is None:
                return False
            try:
                rc, out = await self._runner(["inspect", "-f", "{{.State.Running}}", self._name])
                return rc == 0 and str(out).strip().lower() == "true"
            except Exception:
                return False

        return _check()


class _BranchRconQuiesceAdapter:
    def __init__(
        self,
        host: str,
        port: int,
        password: str,
        client_factory: Callable | None,
    ) -> None:
        self._host = host
        self._port = port
        self._password = password
        self._factory = client_factory or AsyncRCONClient

    async def _client(self) -> Any:
        client = self._factory(self._host, self._port, self._password)
        await client.connect()
        return client

    async def save_off(self) -> Any:
        client = await self._client()
        try:
            return await client.send_command("save-off")
        finally:
            await client.close()

    async def save_all_flush(self, timeout: float = 30.0) -> str:  # noqa: ARG002
        client = await self._client()
        try:
            return await client.send_command("save-all flush")
        finally:
            await client.close()

    async def save_on(self) -> Any:
        client = await self._client()
        try:
            return await client.send_command("save-on")
        finally:
            await client.close()


class _ServerSaveOffStore:
    def __init__(self, session_factory: Callable | None) -> None:
        self._sf = session_factory

    async def set_save_off_active(self, server_id: str, active: bool) -> Any:
        if self._sf is None:
            return None
        async with self._sf() as session:
            from sqlalchemy import update

            stmt = (
                update(ServerModel)
                .where(ServerModel.id == server_id)
                .values(rcon_save_off_active=bool(active))
            )
            await session.execute(stmt)
            await session.commit()
        return None


_branch_starts: dict[str, asyncio.Event] = {}


def interrupt_branch_start(server_id: str) -> None:
    if pending := _branch_starts.get(server_id):
        pending.set()


def _check_branch_start(server_id: str) -> None:
    if (pending := _branch_starts.get(server_id)) and pending.is_set():
        raise InfrastructureError("Branch start interrupted by emergency isolation")


def _leased_start(operation):
    @wraps(operation)
    async def run(self, request, **kwargs):
        manager = get_lifecycle_lease_manager()
        sid = request.server_id
        async with manager.acquire(sid, holder="branch-start") as lease:
            previous = _branch_starts.get(sid)
            if previous is None:
                _branch_starts[sid] = asyncio.Event()
            try:
                _check_branch_start(sid)
                result = await operation(self, request=request, **kwargs)
                await manager.assert_current(lease)
                return result
            finally:
                if previous is None:
                    _branch_starts.pop(sid, None)

    return run


class BranchRuntimeService:
    def __init__(
        self,
        layout: HostStateLayout,
        *,
        session_factory: Any = None,
        engine: Any = None,
        admission_scheduler: Any = None,
        branch_service: GitBranchService | None = None,
        clean_export_service: CleanExportService | None = None,
        class_c_service: ClassCSnapshotService | None = None,
        secret_vault: ServerSecretVault | None = None,
        lockfile_service: LockfileService | None = None,
        data_template_service: DataTemplateService | None = None,
        docker_runner: Callable | None = None,
        rcon_client_factory: Callable | None = None,
    ) -> None:
        self.layout = layout
        self.session_factory = session_factory
        self.engine = engine
        self.admission_scheduler = admission_scheduler or RuntimeAdmissionScheduler(engine=engine)
        self.branch_service = branch_service or GitBranchService(layout)
        self.clean_export_service = clean_export_service or CleanExportService(
            layout, branch_service=self.branch_service
        )
        self.class_c_service = class_c_service or ClassCSnapshotService(layout)
        self.secret_vault = secret_vault or ServerSecretVault(layout)
        self.lockfile_service = lockfile_service or LockfileService(layout)
        self.data_template_service = data_template_service
        self.docker_runner = docker_runner
        if self.docker_runner is None:

            async def _default_runner(args: list[str]) -> tuple[int, str]:
                import asyncio as _a

                proc = await _a.create_subprocess_exec(
                    "docker",
                    *args,
                    stdout=_a.subprocess.PIPE,
                    stderr=_a.subprocess.STDOUT,
                )
                stdout, _ = await proc.communicate()
                out = stdout.decode("utf-8", errors="replace").strip()
                return proc.returncode or 0, out

            self.docker_runner = _default_runner
        self.rcon_client_factory = rcon_client_factory
        self._rcon_credentials: dict[str, tuple[str, int, str]] = {}
        self._rcon_clients: dict[str, tuple[tuple[str, int, str], PersistentRCONClient]] = {}
        self._rcon_client_servers: dict[str, str] = {}
        _BRANCH_RUNTIME_SERVICES.add(self)

    async def _close_rcon_client(self, runtime_id: str) -> None:
        if runtime_id not in self._rcon_credentials:
            self._rcon_client_servers.pop(runtime_id, None)
        cached = self._rcon_clients.pop(runtime_id, None)
        if cached is not None:
            with contextlib.suppress(Exception):
                await cached[1].close()

    async def close_for_server(self, server_id: str) -> None:
        runtime_ids = tuple(
            rid for rid, sid in self._rcon_client_servers.items() if sid == server_id
        )
        for runtime_id in runtime_ids:
            self._rcon_credentials.pop(runtime_id, None)
            await self._close_rcon_client(runtime_id)

    async def close(self) -> None:
        for runtime_id in tuple(self._rcon_clients):
            await self._close_rcon_client(runtime_id)

    async def _session(self) -> Any:
        if self.session_factory is None:
            return None
        return self.session_factory()

    async def _reconcile_stale_active_runtimes(
        self,
        server_id: str,
        server_root: str | os.PathLike[str],
    ) -> int:
        """Reap dead/missing Docker branch runtimes before admission checks."""
        if self.session_factory is None or self.docker_runner is None:
            return 0

        async with self.session_factory() as session:
            healed_ids = await reconcile_stale_branch_runtimes(
                session,
                server_id=server_id,
                docker_runner=self.docker_runner,
                branch_service=self.branch_service,
                server_roots={server_id: server_root},
            )
            if healed_ids:
                await session.commit()
            return len(healed_ids)

    async def _run_force_upgrade_rehearsal(
        self,
        *,
        request: BranchStartRequest,
        runtime_id: str,
        export_root: Path,
        host_mount: str,
        image: str,
        uid: int,
        gid: int,
        lockfile: Any,
        effective_jvm_flags: list[str] | None,
        memory_min_mb: int,
        memory_max_mb: int,
        cpu_cores: int,
        effective_cpu_affinity: str,
        secrets: Mapping[str, str] | None,
        disk_usage_fn: Callable[[Path | str], Any] = shutil.disk_usage,
    ) -> None:
        """Run one-shot ``--forceUpgrade`` converter container on the isolated export.

        Streams progress/heartbeat logs, waits for ``Done (...s)!`` (then graceful
        ``docker stop -t 30``) or clean exit ``0`` with WorldUpdater completion evidence,
        and ALWAYS inspects the full container log for chunk/region/DFU errors.
        """
        from app.modules.server.infrastructure.signal_detection import (
            has_world_upgrade_completion,
            matches_boot_done_regex,
            scan_world_upgrade_errors,
        )

        async def _emit(msg: str) -> None:
            cb = request.on_log
            if cb is None:
                return
            with contextlib.suppress(Exception):
                res = cb(msg)
                if inspect.isawaitable(res):
                    await res

        world_bytes, required_bytes, free_bytes = await asyncio.to_thread(
            check_force_upgrade_disk_space,
            export_root,
            disk_usage_fn=disk_usage_fn,
        )
        mib = 1024 * 1024
        await _emit(
            f"[FORCE-UPGRADE] Disk space pre-flight passed: world={world_bytes // mib} MiB, "
            f"required={required_bytes // mib} MiB, free={free_bytes // mib} MiB."
        )

        short_id = (str(runtime_id).replace("-", "")[:8] or uuid.uuid4().hex[:8]).lower()
        converter_name = f"onx-forceupg-{short_id}"
        converter_cmd = build_force_upgrade_cmd(
            lockfile=lockfile,
            startup_jar=request.startup_jar,
            jvm_flags=effective_jvm_flags,
            memory_min_mb=memory_min_mb,
            memory_max_mb=memory_max_mb,
            cpu_cores=cpu_cores,
            image=image,
            export_root=export_root,
        )
        converter_create_args = build_force_upgrade_docker_create_args(
            container_name=converter_name,
            image=image,
            network=resolve_docker_network(),
            memory_max_mb=memory_max_mb,
            cpu_cores=cpu_cores,
            cpu_affinity=effective_cpu_affinity,
            export_root=export_root,
            host_mount=host_mount,
            uid=uid,
            gid=gid,
            server_id=request.server_id,
            branch_name=request.branch_name,
            runtime_id=runtime_id,
            cmd=converter_cmd,
            secrets=secrets,
        )

        timeout_seconds = max(1.0, float(request.force_upgrade_timeout_seconds))
        poll_interval = max(0.01, float(request.force_upgrade_poll_interval))
        created = False

        try:
            await _emit(
                f"[FORCE-UPGRADE] Starting one-shot world rehearsal container '{converter_name}' "
                f"(timeout {int(timeout_seconds)}s)..."
            )
            rc, out = await self.docker_runner(converter_create_args)
            if rc != 0:
                raise InfrastructureError(
                    f"World rehearsal (--forceUpgrade) container creation failed: {out}"
                )
            created = True

            rc, out = await self.docker_runner(["start", converter_name])
            if rc != 0:
                raise InfrastructureError(
                    f"World rehearsal (--forceUpgrade) container start failed: {out}"
                )

            loop = asyncio.get_running_loop()
            started_mono = loop.time()
            last_heartbeat = started_mono
            seen_lines = 0
            completed_reason: str | None = None
            failure_reason: str | None = None

            while True:
                rc_ins, out_ins = await self.docker_runner(
                    [
                        "inspect",
                        "-f",
                        "{{.State.Running}}|{{.State.ExitCode}}",
                        converter_name,
                    ]
                )
                is_running = False
                exit_code: int | None = None
                if rc_ins == 0 and out_ins:
                    parts = str(out_ins).strip().split("|", 1)
                    is_running = parts[0].strip().lower() == "true"
                    if len(parts) > 1 and parts[1].strip():
                        with contextlib.suppress(ValueError):
                            exit_code = int(parts[1].strip())

                rc_log, out_log = await self.docker_runner(["logs", converter_name])
                log_lines = str(out_log).splitlines() if rc_log == 0 and out_log else []
                if len(log_lines) > seen_lines:
                    for raw_line in log_lines[seen_lines:]:
                        if any(
                            tok in raw_line
                            for tok in (
                                "WorldUpdater",
                                "WorldUpgrader",
                                "Upgrading",
                                "Counting chunks",
                                "% completed",
                                "Finished upgrading",
                                "All chunks are up to date",
                                "Done (",
                            )
                        ):
                            await _emit(f"[FORCE-UPGRADE] {raw_line.strip()[:240]}")
                    seen_lines = len(log_lines)

                if is_running and matches_boot_done_regex(log_lines):
                    await _emit(
                        "[FORCE-UPGRADE] Server reached Done; sending graceful stop "
                        "(docker stop -t 30) to flush converted chunks..."
                    )
                    await self.docker_runner(["stop", "-t", "30", converter_name])
                    completed_reason = "boot_done_graceful_stop"
                    break

                if not is_running:
                    if exit_code == 0 and has_world_upgrade_completion(log_lines):
                        completed_reason = "clean_exit_after_world_updater"
                    elif exit_code == 0:
                        failure_reason = (
                            "World rehearsal (--forceUpgrade) exited with code 0 "
                            "before WorldUpdater completion or server readiness."
                        )
                    else:
                        failure_reason = (
                            f"World rehearsal (--forceUpgrade) exited unexpectedly "
                            f"with code {exit_code if exit_code is not None else 'unknown'}."
                        )
                    break

                now_mono = loop.time()
                elapsed = now_mono - started_mono
                if elapsed >= timeout_seconds:
                    await _emit(
                        f"[FORCE-UPGRADE] Timeout after {int(elapsed)}s; "
                        f"killing '{converter_name}'."
                    )
                    with contextlib.suppress(Exception):
                        await self.docker_runner(["kill", converter_name])
                    failure_reason = (
                        f"World rehearsal (--forceUpgrade) timed out after "
                        f"{int(timeout_seconds)}s."
                    )
                    break

                if now_mono - last_heartbeat >= 15.0:
                    await _emit(
                        f"[FORCE-UPGRADE] Still converting chunks ({int(elapsed)}s elapsed)..."
                    )
                    last_heartbeat = now_mono

                await asyncio.sleep(poll_interval)

            # Mandatory post-pass full log capture & chunk/region/DFU error inspection.
            rc_full, out_full = await self.docker_runner(["logs", converter_name])
            full_log_lines = str(out_full).splitlines() if rc_full == 0 and out_full else []
            chunk_errors = scan_world_upgrade_errors(full_log_lines)
            if chunk_errors:
                for err_line in chunk_errors[:5]:
                    await _emit(f"[FORCE-UPGRADE] ERROR: {err_line[:240]}")
                preview = "; ".join(chunk_errors[:3])
                raise InfrastructureError(
                    f"World rehearsal (--forceUpgrade) detected {len(chunk_errors)} "
                    f"chunk/region error(s): {preview}"
                )

            if failure_reason is not None or completed_reason is None:
                raise InfrastructureError(
                    failure_reason or "World rehearsal (--forceUpgrade) failed to complete."
                )

            await _emit(
                f"[FORCE-UPGRADE] World rehearsal passed cleanly ({completed_reason}, "
                "0 chunk/region errors)."
            )
        finally:
            if created:
                with contextlib.suppress(Exception):
                    await self.docker_runner(["rm", "-f", converter_name])

    async def _record_starting(self, server_id: str, runtime_id: str, cid: str) -> None:
        if self.session_factory is not None:
            async with self.session_factory() as session:
                runtime = await session.get(ServerRuntimeModel, runtime_id)
                if runtime is None or runtime.server_id != server_id:
                    raise InfrastructureError("Branch runtime no longer exists")
                runtime.status = "starting"
                runtime.started_at = _dt.datetime.now(_dt.UTC)
                runtime.stopped_at = None
                if cid:
                    runtime.container_id = cid
                await session.commit()
        _check_branch_start(server_id)

    @_leased_start
    async def start_branch_runtime(self, request: BranchStartRequest) -> BranchStartResult:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        if str(request.server_mode).lower() == "simple":
            raise ServerModeVersioningDisabledError()
        require_docker_provider(request.server_provider)
        if request.branch_name == "main":
            raise ValidationError(
                "Branch runtime engine only launches non-main branches",
                field="branch_name",
            )

        # Mode guard (fail-closed).
        if self.session_factory is not None:
            async with self.session_factory() as _s:
                await ensure_versioning_allowed(request.server_id, session=_s)

        from app.modules.versioning.application.repo_lease import RepoLeaseManager

        async with RepoLeaseManager(locks_dir=self.layout.locks).acquire(
            request.server_id, holder="branch-export"
        ):
            return await self._start_from_revision(request)

    async def _start_from_revision(self, request: BranchStartRequest) -> BranchStartResult:
        git_branch = await asyncio.to_thread(
            self.branch_service.get_branch,
            request.server_id,
            request.server_root,
            request.branch_name,
        )
        if git_branch is None:
            raise NotFoundError(f"Branch '{request.branch_name}' not found")
        commit_sha = request.commit_sha or git_branch.sha

        from app.modules.server.application.branch_settings import load_committed_runtime_overrides

        if request.commit_sha is not None and not re.fullmatch(r"[0-9a-fA-F]{4,64}", commit_sha):
            raise ValidationError("Invalid commit SHA", field="commit_sha")
        rt_overrides = await asyncio.to_thread(
            load_committed_runtime_overrides, self.layout.repo_dir(request.server_id), commit_sha
        )

        effective_req_memory_max = (
            request.requested_memory_mb
            if request.requested_memory_mb is not None
            else rt_overrides.get("max_memory_mb", request.default_memory_mb)
        )
        effective_req_memory_min = (
            rt_overrides.get("min_memory_mb")
            if rt_overrides.get("min_memory_mb") is not None
            else request.requested_memory_min_mb
        )
        effective_req_cpu_cores = (
            request.requested_cpu_cores
            if request.requested_cpu_cores is not None
            else rt_overrides.get("cpu_cores", request.default_cpu_cores)
        )
        effective_cpu_affinity = (
            rt_overrides.get("cpu_affinity")
            if "cpu_affinity" in rt_overrides
            else request.cpu_affinity
        )
        effective_jvm_args = (
            rt_overrides.get("java_args")
            if "java_args" in rt_overrides
            else request.jvm_args
        )
        effective_jvm_flags = (
            shlex.split(effective_jvm_args)
            if isinstance(effective_jvm_args, str) and effective_jvm_args.strip()
            else None
        )

        lockfile = request.lockfile
        if lockfile is None:
            from app.modules.plugin.application.branch_plugins import resolve_branch_lockfile

            lockfile = resolve_branch_lockfile(
                request.server_id,
                Path(request.server_root),
                request.branch_name,
                layout=self.layout,
                commit_sha=commit_sha,
            )

        secrets = request.secrets
        if secrets is None:
            try:
                secrets = self.secret_vault.load_server_secrets(request.server_id)
            except Exception:
                secrets = {}
        secrets = dict(secrets or {})

        self.clean_export_service.assert_no_unresolved_secrets(
            request.server_id, request.server_root, commit_sha, secrets=secrets
        )

        # validate data template (M4)
        template_dir = None
        if request.data_template_id:
            if self.session_factory is None:
                raise ValidationError(
                    "Database session required to resolve data template",
                    field="data_template_id",
                )
            async with self.session_factory() as session:
                row = await session.get(ServerDataTemplateModel, request.data_template_id)
                if row is None or row.server_id != request.server_id:
                    raise NotFoundError(
                        f"Data template '{request.data_template_id}' not found"
                    )
                if row.status != "ready":
                    raise ValidationError("Data template not ready", field="data_template_id")
                allowed_root = self.layout.data_templates_dir(request.server_id)
                candidate = Path(row.storage_path)
                check_not_symlink_or_reparse(candidate)
                try:
                    allowed_real = os.path.realpath(allowed_root)
                    cand_real = os.path.realpath(candidate)
                    if (
                        os.path.commonpath([allowed_real, cand_real]) != allowed_real
                        or cand_real == allowed_real
                    ):
                        raise ValidationError(
                            "Data template storage path outside server template directory",
                            field="data_template_id",
                        )
                except ValueError as exc:
                    raise ValidationError(
                        "Data template storage path outside server template directory",
                        field="data_template_id",
                    ) from exc
                marker = candidate / ".onx-complete.json"
                if not marker.is_file() or marker.is_symlink():
                    raise ValidationError("Data template marker missing", field="data_template_id")
                template_dir = row.storage_path

        # Check if this branch already has a provisioned stopped container on disk.
        existing_stopped_rt = None
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                br_res = await session.execute(
                    _select(ServerBranchModel).where(
                        ServerBranchModel.server_id == request.server_id,
                        ServerBranchModel.name == request.branch_name,
                    )
                )
                br_row = br_res.scalars().first()
                if br_row is not None and br_row.active_runtime_id:
                    cand_rt = await session.get(ServerRuntimeModel, br_row.active_runtime_id)
                    if cand_rt is not None and cand_rt.status in _RESUMABLE_BRANCH_STATUSES:
                        existing_stopped_rt = cand_rt
                if existing_stopped_rt is None:
                    rt_res = await session.execute(
                        _select(ServerRuntimeModel)
                        .where(
                            ServerRuntimeModel.server_id == request.server_id,
                            ServerRuntimeModel.branch_name == request.branch_name,
                            ServerRuntimeModel.status.in_(_RESUMABLE_BRANCH_STATUSES),
                        )
                        .order_by(ServerRuntimeModel.started_at.desc())
                    )
                    existing_stopped_rt = rt_res.scalars().first()

        if existing_stopped_rt is not None:
            raw_export = str(getattr(existing_stopped_rt, "export_path", None) or "").strip()
            existing_export = Path(raw_export) if raw_export else None
            stale_export = _needs_fresh_export_for_stopped_runtime(
                existing_export, lockfile=lockfile
            )
            if (
                request.data_template_id in (None, existing_stopped_rt.data_template_id)
                and existing_export is not None
                and existing_export.is_dir()
                and not stale_export
            ):
                return await self._resume_stopped_runtime(
                    request=replace(
                        request,
                        requested_memory_mb=effective_req_memory_max,
                        requested_cpu_cores=effective_req_cpu_cores,
                    ),
                    runtime=existing_stopped_rt,
                    commit_sha=commit_sha,
                    export_root=existing_export,
                    lockfile=lockfile,
                    secrets=secrets,
                    rt_overrides=rt_overrides,
                )
            # New data_template_id, missing export dir, or changed loader/LEC/MC ->
            # destroy stale stopped container and perform a fresh Clean Export.
            with contextlib.suppress(Exception):
                await self.destroy_branch_runtime(
                    request.server_id,
                    request.server_root,
                    request.branch_name,
                    runtime_id=existing_stopped_rt.id,
                    keep_port_assignment=False,
                )

        # dynamic class c
        dynamic_class_c: set[str] = set()
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                res = await session.execute(
                    _select(ServerDynamicClassCModel).where(
                        ServerDynamicClassCModel.server_id == request.server_id
                    )
                )
                for r in res.scalars().all():
                    dynamic_class_c.add(r.relpath)

        runtime_id = uuid.uuid4().hex
        export_root = Path(request.server_root) / ".onx" / "branch-exports" / runtime_id
        parent = export_root.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if os.name == "posix":
            check_not_symlink_or_reparse(parent)

        # Reconcile any dead/missing Docker branch runtimes before admission checks
        # so zombie DB rows never permanently block new branch tests.
        await self._reconcile_stale_active_runtimes(
            request.server_id, request.server_root
        )

        port_set = request.port_set
        allocate = port_set is None

        effective_server_type = (
            getattr(getattr(lockfile, "loader", None), "id", None) or request.server_type
        )
        decision = await self.admission_scheduler.admit_branch_runtime(
            server_id=request.server_id,
            branch_name=request.branch_name,
            commit_sha=commit_sha,
            server_type=effective_server_type,
            runtime_id=runtime_id,
            requested_memory_mb=effective_req_memory_max,
            requested_cpu_cores=effective_req_cpu_cores,
            max_concurrent_branch_runs=request.max_concurrent_branch_runs,
            port_set=request.port_set,
            allocate_ports=allocate,
            include_query=request.include_query,
            plugin_port_names=request.plugin_port_names,
            check_os_ports=request.check_os_ports,
            data_template_id=request.data_template_id,
            allow_public_test_join=request.allow_public_test_join,
            export_path=str(export_root),
            persist_runtime=True,
        )
        port_set = decision.port_set
        memory_max_mb = decision.memory_max_mb
        memory_min_mb = (
            min(int(effective_req_memory_min), memory_max_mb)
            if effective_req_memory_min is not None
            else decision.memory_min_mb
        )
        cpu_cores = decision.cpu_cores

        container_name = build_branch_container_name(
            request.server_id, request.branch_name, runtime_id
        )

        try:
            uncommitted_changes_warning = await asyncio.to_thread(
                self.branch_service.has_uncommitted_changes,
                request.server_id,
                request.server_root,
                request.branch_name,
            )
        except Exception:
            uncommitted_changes_warning = False

        locked = False
        newly_allocated = allocate
        try:
            await asyncio.to_thread(
                self.branch_service.lock_worktree,
                request.server_id,
                request.server_root,
                request.branch_name,
                reason=f"runtime:{runtime_id}",
            )
            locked = True

            rcon_password = generate_rcon_password()

            with _ephemeral_class_c_overlay(
                self.layout, request.server_id, runtime_id, self.class_c_service
            ) as overlay_dir:
                export_req = CleanExportRequest(
                    server_id=request.server_id,
                    server_root=request.server_root,
                    commit_sha=commit_sha,
                    destination=export_root,
                    lockfile=lockfile,
                    panel_properties=port_set.to_panel_properties(rcon_password),
                    jvm_args=effective_jvm_args,
                    memory_min_mb=memory_min_mb,
                    memory_max_mb=memory_max_mb,
                    cpu_cores=cpu_cores,
                    secrets=secrets,
                    data_template_dir=template_dir,
                    class_c_overlay_dir=overlay_dir,
                    dynamic_class_c=frozenset(dynamic_class_c),
                    export_id=runtime_id,
                )
                export_task = asyncio.create_task(
                    asyncio.to_thread(self.clean_export_service.export, export_req)
                )
                try:
                    await asyncio.shield(export_task)
                except BaseException:
                    with contextlib.suppress(BaseException):
                        await export_task
                    with contextlib.suppress(Exception):
                        _destroy_export_root(request.server_root, export_root)
                    raise

            image = request.image
            if not image:
                effective_mc = getattr(lockfile, "mc", None) or request.minecraft_version
                image = resolve_docker_image(minecraft_version=effective_mc)
            image = validate_docker_image(image)

            uid, gid = resolve_non_root_user(request.uid, request.gid)
            host_mount = resolve_host_mount_path(str(export_root))

            cmd = _argfile_launch_cmd(
                lockfile, export_root=export_root, require_present=True
            )
            if cmd is None:
                cmd = build_docker_server_cmd(
                    startup_jar=request.startup_jar,
                    jvm_flags=effective_jvm_flags,
                    memory_min_mb=memory_min_mb,
                    memory_max_mb=memory_max_mb,
                    cpu_cores=cpu_cores,
                    image=image,
                    force_itzg_entrypoint=True,
                )

            create_args = build_branch_docker_create_args(
                container_name=container_name,
                image=image,
                network=resolve_docker_network(),
                port_set=port_set,
                memory_min_mb=memory_min_mb,
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
                cpu_affinity=effective_cpu_affinity,
                jvm_flags=effective_jvm_flags,
                export_root=export_root,
                host_mount=host_mount,
                uid=uid,
                gid=gid,
                server_id=request.server_id,
                branch_name=request.branch_name,
                runtime_id=runtime_id,
                commit_sha=commit_sha,
                cmd=cmd,
                host_ip=request.host_ip,
                lockfile=lockfile,
            )

            if request.force_upgrade_world:
                await asyncio.to_thread(check_force_upgrade_disk_space, export_root)

            await prepare_data_ownership(
                export_root,
                uid=uid,
                gid=gid,
                image=image,
                mount_source=host_mount,
                run_docker=self.docker_runner,
            )

            world_rehearsal_status: str | None = None
            if request.force_upgrade_world:
                await self._run_force_upgrade_rehearsal(
                    request=request,
                    runtime_id=runtime_id,
                    export_root=export_root,
                    host_mount=host_mount,
                    image=image,
                    uid=uid,
                    gid=gid,
                    lockfile=lockfile,
                    effective_jvm_flags=effective_jvm_flags,
                    memory_min_mb=memory_min_mb,
                    memory_max_mb=memory_max_mb,
                    cpu_cores=cpu_cores,
                    effective_cpu_affinity=effective_cpu_affinity,
                    secrets=secrets,
                )
                world_rehearsal_status = "passed"

            rc, out = await self.docker_runner(create_args)
            if rc != 0:
                raise RuntimeError(f"docker create failed: {out}")
            container_id = str(out).strip()

            await self._record_starting(request.server_id, runtime_id, container_id)
            rc, out = await self.docker_runner(["start", container_name])
            _check_branch_start(request.server_id)
            if rc != 0:
                raise RuntimeError(f"docker start failed: {out}")

            # Record "starting" until Minecraft readiness confirms the branch is online.
            if self.session_factory is not None:
                async with self.session_factory() as session:
                    rt = await session.get(ServerRuntimeModel, runtime_id)
                    if rt is not None:
                        rt.status = "starting"
                        rt.container_id = container_id
                    import sqlalchemy as _sqlalchemy

                    br = await session.execute(
                        _sqlalchemy.select(ServerBranchModel).where(
                            ServerBranchModel.server_id == request.server_id,
                            ServerBranchModel.name == request.branch_name,
                        )
                    )
                    branch_row = br.scalars().first()
                    if branch_row is not None:
                        branch_row.runtime_status = "starting"
                    await session.commit()

            await self._close_rcon_client(runtime_id)
            self._rcon_credentials[runtime_id] = (
                "127.0.0.1",
                port_set.rcon_port,
                rcon_password,
            )
            self._rcon_client_servers[runtime_id] = request.server_id

            _check_branch_start(request.server_id)
            with contextlib.suppress(Exception):
                from app.modules.exposure.application.commands import (
                    reconcile_pending_exposure_on_start,
                )

                await reconcile_pending_exposure_on_start(
                    request.server_id, request.branch_name
                )

            return BranchStartResult(
                runtime_id=runtime_id,
                server_id=request.server_id,
                branch_name=request.branch_name,
                commit_sha=commit_sha,
                container_name=container_name,
                container_id=container_id,
                port_set=port_set,
                export_path=str(export_root),
                data_template_id=request.data_template_id,
                allow_public_test_join=request.allow_public_test_join,
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
                uncommitted_changes_warning=uncommitted_changes_warning,
                world_rehearsal_status=world_rehearsal_status,
            )
        except BaseException:
            # rollback
            self._rcon_credentials.pop(runtime_id, None)
            await self._close_rcon_client(runtime_id)
            with contextlib.suppress(Exception):
                await self.docker_runner(["rm", "-f", container_name])
            with contextlib.suppress(Exception):
                _destroy_export_root(request.server_root, export_root)
            if locked:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self.branch_service.unlock_worktree,
                        request.server_id,
                        request.server_root,
                        request.branch_name,
                        expected_reason=f"runtime:{runtime_id}",
                        ignore_unlocked=True,
                    )
            if newly_allocated and port_set is not None:
                with contextlib.suppress(Exception):
                    release_port_set(port_set)
            if self.session_factory is not None:
                with contextlib.suppress(Exception):
                    async with self.session_factory() as session:
                        rt = await session.get(ServerRuntimeModel, runtime_id)
                        if rt is not None:
                            rt.status = "crashed"
                            import datetime as _dt

                            rt.stopped_at = _dt.datetime.now(_dt.UTC)
                        from sqlalchemy import update as _upd

                        await session.execute(
                            _upd(ServerBranchModel)
                            .where(
                                ServerBranchModel.server_id == request.server_id,
                                ServerBranchModel.name == request.branch_name,
                            )
                            .values(
                                runtime_status="stopped",
                                active_runtime_id=None,
                                active_commit_sha=None,
                                active_data_template_id=None,
                                port_set_json=None,
                            )
                        )
                        await session.commit()
            raise

    @_leased_start
    async def _resume_stopped_runtime(
        self,
        *,
        request: BranchStartRequest,
        runtime: ServerRuntimeModel,
        commit_sha: str,
        export_root: Path,
        lockfile: Any,
        secrets: Mapping[str, str],
        rt_overrides: dict[str, Any] | None = None,
    ) -> BranchStartResult:
        """Start an existing stopped branch container, syncing worktree Class-A/B updates."""
        if self.session_factory is not None:
            async with self.session_factory() as _s:
                await ensure_versioning_allowed(request.server_id, session=_s)

        runtime_id = runtime.id

        # Reconcile stale active branch runtimes and enforce host RAM/CPU budget
        # before resuming a stopped branch container.
        await self._reconcile_stale_active_runtimes(
            request.server_id, request.server_root
        )
        previous_ports = None
        if getattr(runtime, "port_set_json", None):
            with contextlib.suppress(Exception):
                previous_ports = HostPortSet.from_dict(runtime.port_set_json)
        if previous_ports is None and self.session_factory is not None:
            with contextlib.suppress(Exception):
                async with self.session_factory() as _ps:
                    br_res = await _ps.execute(
                        select(ServerBranchModel).where(
                            ServerBranchModel.server_id == request.server_id,
                            ServerBranchModel.name == request.branch_name,
                        )
                    )
                    br_row = br_res.scalars().first()
                    if br_row is not None and getattr(br_row, "port_set_json", None):
                        previous_ports = HostPortSet.from_dict(br_row.port_set_json)
        port_set = request.port_set or previous_ports

        container_name = build_branch_container_name(
            request.server_id, request.branch_name, runtime_id
        )
        try:
            uncommitted_changes_warning = await asyncio.to_thread(
                self.branch_service.has_uncommitted_changes,
                request.server_id,
                request.server_root,
                request.branch_name,
            )
        except Exception:
            uncommitted_changes_warning = False

        overrides = rt_overrides or {}
        decision = await self.admission_scheduler.admit_branch_runtime(
            server_id=request.server_id,
            branch_name=request.branch_name,
            commit_sha=commit_sha,
            server_type=getattr(getattr(lockfile, "loader", None), "id", None)
            or request.server_type,
            runtime_id=runtime_id,
            requested_memory_mb=request.requested_memory_mb,
            requested_cpu_cores=request.requested_cpu_cores,
            max_concurrent_branch_runs=request.max_concurrent_branch_runs,
            port_set=port_set,
            allocate_ports=port_set is None,
            check_os_ports=request.check_os_ports,
            data_template_id=runtime.data_template_id,
            allow_public_test_join=request.allow_public_test_join,
            export_path=str(export_root),
            resume=True,
        )
        if decision.port_set is None:
            raise ValidationError("Stopped runtime missing port set", field="port_set")
        port_conflict = decision.port_set != port_set
        if port_conflict:
            if port_set is not None:
                release_port_set(port_set)
            port_set = decision.port_set

        # Re-lock worktree while container is running.
        locked = False
        started_container = False
        try:
            await asyncio.to_thread(
                self.branch_service.lock_worktree,
                request.server_id,
                request.server_root,
                request.branch_name,
                reason=f"runtime:{runtime_id}",
            )
            locked = True

            if lockfile is not None and export_root.is_dir():
                from app.modules.plugin.application.branch_plugins import (
                    sync_lockfile_addons_to_dir,
                )
                from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

                effective_server_type = (
                    getattr(getattr(lockfile, "loader", None), "id", None)
                    or request.server_type
                )
                sync_lockfile_addons_to_dir(
                    effective_server_type,
                    export_root,
                    lockfile,
                    ArtifactCas(self.layout.cas),
                    prune=True,
                )

            rcon_password = self._resolve_rcon_password(runtime) or generate_rcon_password()

            # Compute effective resume specs upfront so we can detect RAM/CPU/JVM/image/
            # exposure changes that require recreating the stopped container.
            effective_mc = getattr(lockfile, "mc", None) or request.minecraft_version
            target_image = validate_docker_image(
                request.image or resolve_docker_image(minecraft_version=effective_mc)
            )
            eff_min_mem = (
                overrides.get("min_memory_mb")
                if overrides.get("min_memory_mb") is not None
                else request.requested_memory_min_mb
            )
            eff_aff = (
                overrides.get("cpu_affinity")
                if "cpu_affinity" in overrides
                else request.cpu_affinity
            )
            eff_jvm_str = (
                overrides.get("java_args")
                if "java_args" in overrides
                else request.jvm_args
            )
            eff_jvm_flags = (
                shlex.split(eff_jvm_str)
                if isinstance(eff_jvm_str, str) and eff_jvm_str.strip()
                else None
            )
            memory_max_mb = decision.memory_max_mb
            memory_min_mb = min(
                int(eff_min_mem) if eff_min_mem is not None else decision.memory_min_mb,
                memory_max_mb,
            )
            cpu_cores = decision.cpu_cores

            desired_jvm_lines = _desired_branch_jvm_lines(
                eff_jvm_str=eff_jvm_str,
                memory_min_mb=memory_min_mb,
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
            )
            desired_jvm_digest = _jvm_args_digest("\n".join(desired_jvm_lines))
            existing_jvm_digest = ""
            jvm_args_file = export_root / "user_jvm_args.txt"
            if jvm_args_file.is_file():
                with contextlib.suppress(OSError):
                    existing_jvm_digest = _jvm_args_digest(
                        jvm_args_file.read_text(encoding="utf-8", errors="replace")
                    )
            jvm_args_changed = bool(
                existing_jvm_digest
                and desired_jvm_digest
                and existing_jvm_digest != desired_jvm_digest
            )

            previous_commit = str(getattr(runtime, "commit_id", None) or "")
            dynamic = frozenset()
            if previous_commit != commit_sha and self.session_factory is not None:
                async with self.session_factory() as session:
                    dynamic = frozenset(await session.scalars(
                        select(ServerDynamicClassCModel.relpath).where(
                            ServerDynamicClassCModel.server_id == request.server_id
                        )
                    ))
            refresh = CleanExportRequest(
                server_id=request.server_id,
                server_root=request.server_root,
                commit_sha=commit_sha,
                destination=export_root,
                lockfile=lockfile,
                panel_properties=port_set.to_panel_properties(rcon_password),
                jvm_args=eff_jvm_str or "",
                memory_min_mb=memory_min_mb,
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
                secrets=secrets,
                dynamic_class_c=dynamic,
                export_id=runtime_id,
            )
            await asyncio.to_thread(
                self.clean_export_service.refresh_branch, refresh, previous_commit
            )

            needs_recreate = port_conflict or jvm_args_changed or (
                previous_ports is not None and previous_ports != port_set
            )
            if not needs_recreate:
                with contextlib.suppress(Exception):
                    rc_ins, out_ins = await self.docker_runner(
                        [
                            "inspect",
                            "-f",
                            "{{.Config.Image}}|{{.HostConfig.Memory}}|{{.HostConfig.NanoCpus}}|{{.HostConfig.CpusetCpus}}",
                            container_name,
                        ]
                    )
                    if rc_ins == 0 and out_ins and "|" in str(out_ins):
                        ins_parts = str(out_ins).strip().split("|")
                        if len(ins_parts) >= 3:
                            cur_img = ins_parts[0].strip()
                            cur_mem = int(ins_parts[1].strip() or "0")
                            cur_nano = int(ins_parts[2].strip() or "0")
                            cur_aff = ins_parts[3].strip() if len(ins_parts) > 3 else ""
                            exp_mem = (memory_max_mb + 512) * 1024 * 1024
                            exp_nano = int(cpu_cores * 1_000_000_000)
                            if (
                                (cur_img and cur_img != target_image)
                                or (cur_mem > 0 and cur_mem != exp_mem)
                                or cur_nano != exp_nano
                                or cur_aff != str(eff_aff or "")
                            ):
                                needs_recreate = True

            # Start existing container; if absent in Docker or specs/ports changed,
            # cleanly remove the stale container and recreate with updated config.
            container_id = str(getattr(runtime, "container_id", None) or "").strip()
            rc = 1
            out = ""
            if not needs_recreate:
                await self._record_starting(request.server_id, runtime_id, container_id)
                started_container = True
                rc, out = await self.docker_runner(["start", container_name])
                if rc != 0:
                    started_container = False
                _check_branch_start(request.server_id)
                if rc != 0 and (
                    "port is already allocated" in out.lower()
                    or "address already in use" in out.lower()
                ):
                    port_conflict = True
                    needs_recreate = True
                    if self.session_factory is not None:
                        from app.modules.versioning.infrastructure.port_allocator import (
                            allocate_port_set,
                        )

                        release_port_set(port_set)
                        async with self.session_factory() as session:
                            port_set = await allocate_port_set(
                                session,
                                include_query=port_set.query_port is not None,
                                plugin_port_names=tuple(port_set.plugin_ports.keys()),
                                check_os_ports=request.check_os_ports,
                            )

            if needs_recreate or rc != 0:
                # Remove any stale stopped container holding the old name/port bindings
                with contextlib.suppress(Exception):
                    await self.docker_runner(["rm", "-f", container_name])
                if port_conflict and export_root.is_dir():
                    from app.modules.server.application.services.jar_service import (
                        update_server_properties_key,
                    )

                    props_path = export_root / "server.properties"
                    if props_path.is_file():
                        for prop_k, prop_v in port_set.to_panel_properties(rcon_password).items():
                            with contextlib.suppress(Exception):
                                update_server_properties_key(str(props_path), prop_k, prop_v)

                if export_root.is_dir():
                    with contextlib.suppress(OSError):
                        (export_root / "user_jvm_args.txt").write_text(
                            "\n".join(desired_jvm_lines) + "\n", encoding="utf-8"
                        )

                image = target_image
                uid, gid = resolve_non_root_user(request.uid, request.gid)
                host_mount = resolve_host_mount_path(str(export_root))
                cmd = _argfile_launch_cmd(
                    lockfile, export_root=export_root, require_present=True
                )
                if cmd is None:
                    cmd = build_docker_server_cmd(
                        startup_jar=request.startup_jar,
                        jvm_flags=eff_jvm_flags,
                        memory_min_mb=memory_min_mb,
                        memory_max_mb=memory_max_mb,
                        cpu_cores=cpu_cores,
                        image=image,
                        force_itzg_entrypoint=True,
                    )
                create_args = build_branch_docker_create_args(
                    container_name=container_name,
                    image=image,
                    network=resolve_docker_network(),
                    port_set=port_set,
                    memory_min_mb=memory_min_mb,
                    memory_max_mb=memory_max_mb,
                    cpu_cores=cpu_cores,
                    cpu_affinity=eff_aff,
                    jvm_flags=eff_jvm_flags,
                    export_root=export_root,
                    host_mount=host_mount,
                    uid=uid,
                    gid=gid,
                    server_id=request.server_id,
                    branch_name=request.branch_name,
                    runtime_id=runtime_id,
                    commit_sha=commit_sha,
                    cmd=cmd,
                    host_ip=request.host_ip,
                    lockfile=lockfile,
                )
                await prepare_data_ownership(
                    export_root,
                    uid=uid,
                    gid=gid,
                    image=image,
                    mount_source=host_mount,
                    run_docker=self.docker_runner,
                )
                rc_c, out_c = await self.docker_runner(create_args)
                if rc_c != 0:
                    raise RuntimeError(f"docker create failed: {out_c}")
                container_id = str(out_c).strip()
                await self._record_starting(request.server_id, runtime_id, container_id)
                started_container = True
                rc_s, out_s = await self.docker_runner(["start", container_name])
                if rc_s != 0:
                    started_container = False
                _check_branch_start(request.server_id)
                if rc_s != 0:
                    raise RuntimeError(f"docker start failed: {out_s}")

            if self.session_factory is not None:
                async with self.session_factory() as session:
                    import sqlalchemy as _sqlalchemy

                    rt = await session.get(ServerRuntimeModel, runtime_id)
                    if rt is not None:
                        rt.status = "starting"
                        rt.commit_id = commit_sha
                        rt.started_at = _dt.datetime.now(_dt.UTC)
                        rt.port = port_set.game_port
                        rt.port_set_json = port_set.to_dict()
                        rt.allow_public_test_join = bool(request.allow_public_test_join)
                        if container_id:
                            rt.container_id = container_id
                        rt.stopped_at = None
                    br = await session.execute(
                        _sqlalchemy.select(ServerBranchModel).where(
                            ServerBranchModel.server_id == request.server_id,
                            ServerBranchModel.name == request.branch_name,
                        )
                    )
                    branch_row = br.scalars().first()
                    if branch_row is not None:
                        branch_row.runtime_status = "starting"
                        branch_row.active_runtime_id = runtime_id
                        branch_row.active_commit_sha = commit_sha
                        branch_row.port_set_json = port_set.to_dict()
                    await session.commit()

            await self._close_rcon_client(runtime_id)
            self._rcon_credentials[runtime_id] = (
                "127.0.0.1",
                port_set.rcon_port,
                rcon_password,
            )
            self._rcon_client_servers[runtime_id] = request.server_id

            _check_branch_start(request.server_id)
            with contextlib.suppress(Exception):
                from app.modules.exposure.application.commands import (
                    reconcile_pending_exposure_on_start,
                )

                await reconcile_pending_exposure_on_start(
                    request.server_id, request.branch_name
                )

            return BranchStartResult(
                runtime_id=runtime_id,
                server_id=request.server_id,
                branch_name=request.branch_name,
                commit_sha=commit_sha,
                container_name=container_name,
                container_id=container_id or container_name,
                port_set=port_set,
                export_path=str(export_root),
                data_template_id=getattr(runtime, "data_template_id", None),
                allow_public_test_join=bool(request.allow_public_test_join),
                memory_max_mb=memory_max_mb,
                cpu_cores=cpu_cores,
                uncommitted_changes_warning=uncommitted_changes_warning,
            )
        except BaseException:
            stopped_ok = not started_container
            if (pending := _branch_starts.get(request.server_id)) and pending.is_set():
                try:
                    rc_stop, _ = await self.docker_runner(["stop", "-t", "0", container_name])
                    if started_container:
                        stopped_ok = rc_stop == 0
                except Exception:
                    if started_container:
                        stopped_ok = False
            if stopped_ok:
                self._rcon_credentials.pop(runtime_id, None)
                await self._close_rcon_client(runtime_id)
            if stopped_ok and self.session_factory is not None:
                try:
                    from sqlalchemy import update

                    async with self.session_factory() as session:
                        rt = await session.get(ServerRuntimeModel, runtime_id)
                        if rt is not None and rt.status == "starting":
                            prior_status = (
                                runtime.status
                                if runtime.status in _RESUMABLE_BRANCH_STATUSES
                                else "stopped"
                            )
                            rt.status = prior_status
                            rt.commit_id = runtime.commit_id
                            rt.started_at = runtime.started_at
                            rt.allow_public_test_join = runtime.allow_public_test_join
                            rt.stopped_at = runtime.stopped_at
                            await session.execute(
                                update(ServerBranchModel)
                                .where(
                                    ServerBranchModel.server_id == request.server_id,
                                    ServerBranchModel.active_runtime_id == runtime_id,
                                )
                                .values(runtime_status=prior_status)
                            )
                            await session.commit()
                except Exception:
                    logger.exception("Could not release branch admission for %s", runtime_id)
            if locked:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self.branch_service.unlock_worktree,
                        request.server_id,
                        request.server_root,
                        request.branch_name,
                        expected_reason=f"runtime:{runtime_id}",
                        ignore_unlocked=True,
                    )
            raise

    async def stop_branch_runtime(
        self,
        server_id: str,
        server_root: str | os.PathLike[str],
        branch_name: str,
        *,
        runtime_id: str | None = None,
        timeout_seconds: float = 30.0,
        keep_port_assignment: bool = False,
        save_template_name: str | None = None,
        save_template_description: str = "",
        emergency: bool = False,
    ) -> BranchStopResult:
        _ = keep_port_assignment
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()

        # load runtime (L4)
        runtime = None
        if runtime_id:
            if self.session_factory is None:
                raise NotFoundError(
                    f"Runtime '{runtime_id}' not found for branch '{branch_name}'"
                )
            async with self.session_factory() as session:
                runtime = await session.get(ServerRuntimeModel, runtime_id)
            if (
                runtime is None
                or runtime.server_id != server_id
                or runtime.branch_name != branch_name
            ):
                raise NotFoundError(
                    f"Runtime '{runtime_id}' not found for branch '{branch_name}'"
                )
        else:
            # use repo if available
            repo = getattr(self, "versioning_repo", None)
            if repo is not None:
                runtime = await repo.get_active_runtime_for_branch(server_id, branch_name)
            elif self.session_factory is not None:
                async with self.session_factory() as session:
                    from sqlalchemy import select as _select

                    res = await session.execute(
                        _select(ServerRuntimeModel).where(
                            ServerRuntimeModel.server_id == server_id,
                            ServerRuntimeModel.branch_name == branch_name,
                            ServerRuntimeModel.status.in_(("starting", "running")),
                        )
                    )
                    runtime = res.scalars().first()
        if runtime is None:
            raise NotFoundError("No active runtime for branch")

        rid = runtime.id
        container_name = build_branch_container_name(server_id, branch_name, rid)
        if emergency:
            # Pin the exact container, not the shortened name, before destructive work.
            interrupt_branch_start(server_id)
            cid = runtime.container_id
            if not cid and runtime.status == "starting":
                async with asyncio.timeout(10):
                    rc, identity = await self.docker_runner(
                        ["inspect", "-f", "{{.Id}}", container_name]
                    )
                if not rc:
                    cid = identity.strip()
            if not cid or not re.fullmatch(r"[0-9a-f]{64}", cid):
                raise InfrastructureError("Branch runtime identity is not confirmed")
            async with asyncio.timeout(20):
                rc, owner = await self.docker_runner(["inspect", "-f", "{{.Name}}", cid])
                if rc or owner.strip() != f"/{container_name}":
                    raise InfrastructureError("Branch container identity changed")
                await self.docker_runner(["stop", "-t", "0", cid])
                rc, state = await self.docker_runner(["inspect", "-f", "{{.State.Running}}", cid])
                if rc or state.strip() != "false":
                    raise InfrastructureError("Branch runtime exit is not confirmed")
            container_name = cid

        saved_template = None
        exit_code = None
        oom_killed = False
        if not emergency and self.session_factory is not None:
            with contextlib.suppress(Exception):
                async with self.session_factory() as session:
                    rt_stopping = await session.get(ServerRuntimeModel, rid)
                    if rt_stopping is not None and rt_stopping.status in ("starting", "running"):
                        rt_stopping.status = "stopping"
                        from sqlalchemy import update as _upd_stop

                        await session.execute(
                            _upd_stop(ServerBranchModel)
                            .where(
                                ServerBranchModel.server_id == server_id,
                                ServerBranchModel.name == branch_name,
                                ServerBranchModel.active_runtime_id == rid,
                            )
                            .values(runtime_status="stopping")
                        )
                        await session.commit()
        try:
            if not emergency:
                # docker stop
                with contextlib.suppress(Exception):
                    await self.docker_runner(
                        ["stop", "-t", str(int(timeout_seconds)), container_name]
                    )
            # inspect
            with contextlib.suppress(Exception):
                rc, out = await self.docker_runner(["inspect", container_name])
                try:
                    data = json.loads(out)
                    if isinstance(data, list) and data:
                        state = data[0].get("State", {})
                        exit_code = state.get("ExitCode")
                        oom_killed = bool(state.get("OOMKilled", False))
                except Exception:
                    pass

            if save_template_name:
                saved_template = await self.save_data_template(
                    server_id,
                    branch_name,
                    name=save_template_name,
                    description=save_template_description,
                    runtime_id=rid,
                )
        finally:
            await _teardown_branch_exposure_best_effort(server_id, branch_name)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self.branch_service.unlock_worktree,
                    server_id,
                    server_root,
                    branch_name,
                    expected_reason=f"runtime:{rid}",
                    ignore_unlocked=True,
                )
            self._rcon_credentials.pop(rid, None)
            await self._close_rcon_client(rid)
            if self.session_factory is not None:
                with contextlib.suppress(Exception):
                    async with self.session_factory() as session:
                        rt = await session.get(ServerRuntimeModel, rid)
                        if rt is not None:
                            rt.status = "stopped"
                            import datetime as _dt

                            rt.stopped_at = _dt.datetime.now(_dt.UTC)
                            rt.exit_code = exit_code
                            rt.oom_killed = oom_killed
                        from sqlalchemy import update as _upd

                        await session.execute(
                            _upd(ServerBranchModel)
                            .where(
                                ServerBranchModel.server_id == server_id,
                                ServerBranchModel.name == branch_name,
                            )
                            .values(
                                runtime_status="stopped",
                                active_runtime_id=rid,
                                active_commit_sha=getattr(runtime, "commit_id", None),
                                active_data_template_id=getattr(
                                    runtime, "data_template_id", None
                                ),
                                port_set_json=runtime.port_set_json,
                            )
                        )
                        await session.commit()

        return BranchStopResult(
            runtime_id=rid,
            server_id=server_id,
            branch_name=branch_name,
            saved_template=saved_template,
            exit_code=exit_code,
            oom_killed=oom_killed,
        )

    async def destroy_branch_runtime(
        self,
        server_id: str,
        server_root: str | os.PathLike[str],
        branch_name: str,
        *,
        runtime_id: str | None = None,
        timeout_seconds: float = 30.0,
        keep_port_assignment: bool = False,
    ) -> BranchDestroyResult:
        """Explicitly stop, remove, and wipe a provisioned branch container & export."""
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()

        runtime = None
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                if runtime_id:
                    runtime = await session.get(ServerRuntimeModel, runtime_id)
                else:
                    res = await session.execute(
                        _select(ServerRuntimeModel)
                        .where(
                            ServerRuntimeModel.server_id == server_id,
                            ServerRuntimeModel.branch_name == branch_name,
                            ServerRuntimeModel.status.in_(_PROVISIONED_BRANCH_STATUSES),
                        )
                        .order_by(ServerRuntimeModel.started_at.desc())
                    )
                    runtime = res.scalars().first()
                    if runtime is None:
                        br_res = await session.execute(
                            _select(ServerBranchModel).where(
                                ServerBranchModel.server_id == server_id,
                                ServerBranchModel.name == branch_name,
                            )
                        )
                        br = br_res.scalars().first()
                        if br is not None and br.active_runtime_id:
                            runtime = await session.get(ServerRuntimeModel, br.active_runtime_id)

        if (
            runtime is None
            or runtime.server_id != server_id
            or runtime.branch_name != branch_name
        ):
            raise NotFoundError(f"No provisioned container for branch '{branch_name}'")

        rid = runtime.id
        port_set = None
        if getattr(runtime, "port_set_json", None):
            try:
                port_set = HostPortSet.from_dict(runtime.port_set_json)
            except Exception:
                port_set = None
        fallback = Path(server_root) / ".onx" / "branch-exports" / rid
        export_path = Path(getattr(runtime, "export_path", None) or fallback)
        container_name = build_branch_container_name(server_id, branch_name, rid)

        try:
            if runtime.status in ("starting", "running"):
                with contextlib.suppress(Exception):
                    await self.docker_runner(
                        ["stop", "-t", str(int(timeout_seconds)), container_name]
                    )
            with contextlib.suppress(Exception):
                await self.docker_runner(["rm", "-f", container_name])
        finally:
            await _teardown_branch_exposure_best_effort(server_id, branch_name)
            with contextlib.suppress(Exception):
                _destroy_export_root(server_root, export_path)
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    self.branch_service.unlock_worktree,
                    server_id,
                    server_root,
                    branch_name,
                    expected_reason=f"runtime:{rid}",
                    ignore_unlocked=True,
                )
            self._rcon_credentials.pop(rid, None)
            await self._close_rcon_client(rid)
            if port_set is not None and not keep_port_assignment:
                with contextlib.suppress(Exception):
                    release_port_set(port_set)
            if self.session_factory is not None:
                with contextlib.suppress(Exception):
                    async with self.session_factory() as session:
                        rt = await session.get(ServerRuntimeModel, rid)
                        if rt is not None:
                            rt.status = "terminated"
                            import datetime as _dt

                            if rt.stopped_at is None:
                                rt.stopped_at = _dt.datetime.now(_dt.UTC)
                        from sqlalchemy import update as _upd

                        await session.execute(
                            _upd(ServerBranchModel)
                            .where(
                                ServerBranchModel.server_id == server_id,
                                ServerBranchModel.name == branch_name,
                            )
                            .values(
                                runtime_status="stopped",
                                active_runtime_id=None,
                                active_commit_sha=None,
                                active_data_template_id=None,
                                port_set_json=(
                                    runtime.port_set_json if keep_port_assignment else None
                                ),
                            )
                        )
                        await session.commit()

        return BranchDestroyResult(
            runtime_id=rid,
            server_id=server_id,
            branch_name=branch_name,
            container_name=container_name,
            released_ports=not keep_port_assignment,
        )

    async def save_data_template(
        self,
        server_id: str,
        branch_name: str,
        *,
        name: str,
        description: str = "",
        runtime_id: str | None = None,
        template_id: str | None = None,
    ) -> SaveTemplateResult:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        if not isinstance(name, str) or not name or len(name) > 100:
            raise ValidationError("Invalid template name", field="name")

        # resolve runtime (L4)
        runtime = None
        if runtime_id:
            if self.session_factory is None:
                raise NotFoundError(
                    f"Runtime '{runtime_id}' not found for branch '{branch_name}'"
                )
            async with self.session_factory() as session:
                runtime = await session.get(ServerRuntimeModel, runtime_id)
            if (
                runtime is None
                or runtime.server_id != server_id
                or runtime.branch_name != branch_name
            ):
                raise NotFoundError(
                    f"Runtime '{runtime_id}' not found for branch '{branch_name}'"
                )
        elif self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                res = await session.execute(
                    _select(ServerRuntimeModel).where(
                        ServerRuntimeModel.server_id == server_id,
                        ServerRuntimeModel.branch_name == branch_name,
                        ServerRuntimeModel.status.in_(
                            ("starting", "running", "stopped", "terminated")
                        ),
                    )
                )
                runtime = res.scalars().first()
        if runtime is None:
            raise NotFoundError("Runtime not found")
        rid = runtime.id
        export_path = Path(getattr(runtime, "export_path", None) or "")
        if not export_path or not export_path.is_dir():
            raise ValidationError("Export path missing", field="export_path")

        tid = template_id or uuid.uuid4().hex

        port_set = None
        if getattr(runtime, "port_set_json", None):
            try:
                port_set = HostPortSet.from_dict(runtime.port_set_json)
            except Exception:
                port_set = None
        if port_set is None and self.session_factory is not None:  # fallback from branch
                async with self.session_factory() as session:
                    from sqlalchemy import select as _select

                    res = await session.execute(
                        _select(ServerBranchModel).where(
                            ServerBranchModel.server_id == server_id,
                            ServerBranchModel.name == branch_name,
                        )
                    )
                    br = res.scalars().first()
                    if br is not None and br.port_set_json:
                        port_set = HostPortSet.from_dict(br.port_set_json)

        # rcon password
        creds = self._rcon_credentials.get(rid)
        if creds is not None:
            rcon_password = creds[2]
        else:
            rcon_password = None
            props_path = export_path / "server.properties"
            if props_path.is_file():
                try:
                    from app.core.safe_paths import open_safe_path_fd

                    fd = open_safe_path_fd(str(export_path), "server.properties", flags=os.O_RDONLY)
                    try:
                        data = os.read(fd, 1024 * 1024)
                    finally:
                        os.close(fd)
                    for line in data.decode("utf-8", errors="replace").splitlines():
                        if line.strip().startswith("rcon.password="):
                            rcon_password = line.split("=", 1)[1].strip()
                            break
                except Exception:
                    rcon_password = ""
            if rcon_password is None:
                rcon_password = ""

        container_name = build_branch_container_name(server_id, branch_name, rid)
        state_adapter = _BranchContainerStateAdapter(self.docker_runner, container_name)
        rcon_adapter = _BranchRconQuiesceAdapter(
            "127.0.0.1",
            port_set.rcon_port if port_set is not None else 25575,
            rcon_password,
            self.rcon_client_factory,
        )
        save_off_store = _ServerSaveOffStore(self.session_factory)

        svc = self.data_template_service
        if svc is None:
            svc = DataTemplateService(self.layout)
        self.data_template_service = svc

        async with self.session_factory() as session:
            storage_path = await svc.clone(
                server_id,
                export_path,
                tid,
                source_commit_sha=getattr(runtime, "commit_id", None),
                source_branch_name=branch_name,
                rcon=rcon_adapter,
                container_state=state_adapter,
                save_off_store=save_off_store,
                db_session=session,
            )
            # ensure row details
            row = await session.get(ServerDataTemplateModel, tid)
            if row is None:
                row = ServerDataTemplateModel(
                    id=tid,
                    server_id=server_id,
                    name=name,
                    description=description,
                    source_branch_name=branch_name,
                    source_commit_sha=getattr(runtime, "commit_id", None),
                    storage_path=str(storage_path),
                    status="ready",
                )
                session.add(row)
            else:
                row.name = name
                row.description = description
                row.source_branch_name = branch_name
                row.source_commit_sha = getattr(runtime, "commit_id", None)
                row.status = "ready"
                row.storage_path = str(storage_path)
            await session.commit()

        file_count = None
        total_bytes = None
        marker_path = Path(storage_path) / ".onx-complete.json"
        if marker_path.is_file():
            try:
                m = json.loads(marker_path.read_text(encoding="utf-8"))
                file_count = m.get("file_count")
                total_bytes = m.get("total_bytes")
            except Exception:
                pass

        return SaveTemplateResult(
            template_id=tid,
            server_id=server_id,
            name=name,
            storage_path=str(storage_path),
            source_branch_name=branch_name,
            source_commit_sha=getattr(runtime, "commit_id", None),
            file_count=file_count,
            total_bytes=total_bytes,
        )

    async def get_branch_runtime_status(
        self,
        server_id: str,
        branch_name: str,
        *,
        server_root: str | os.PathLike[str] | None = None,
    ) -> dict[str, Any]:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        runtime = None
        branch_row = None
        resolved_root = server_root
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                res = await session.execute(
                    _select(ServerRuntimeModel)
                    .where(
                        ServerRuntimeModel.server_id == server_id,
                        ServerRuntimeModel.branch_name == branch_name,
                        ServerRuntimeModel.status.in_(_PROVISIONED_BRANCH_STATUSES),
                        (ServerRuntimeModel.container_id.is_(None))
                        | (~ServerRuntimeModel.container_id.like("onx-test-%")),
                    )
                    .order_by(ServerRuntimeModel.started_at.desc())
                )
                runtime = res.scalars().first()
                res2 = await session.execute(
                    _select(ServerBranchModel).where(
                        ServerBranchModel.server_id == server_id,
                        ServerBranchModel.name == branch_name,
                    )
                )
                branch_row = res2.scalars().first()
                if runtime is None and branch_row is not None and branch_row.active_runtime_id:
                    cand = await session.get(ServerRuntimeModel, branch_row.active_runtime_id)
                    if cand is not None and cand.status in ("starting", "running", "stopped"):
                        runtime = cand
                if resolved_root is None:
                    from app.modules.server.infrastructure.models import ServerModel

                    srv = await session.get(ServerModel, server_id)
                    if srv is not None:
                        resolved_root = getattr(srv, "root_path", None)

        port_set = None
        if runtime is not None and getattr(runtime, "port_set_json", None):
            try:
                port_set = HostPortSet.from_dict(runtime.port_set_json)
            except Exception:
                port_set = None
        if (
            port_set is None
            and branch_row is not None
            and getattr(branch_row, "port_set_json", None)
        ):
            try:
                port_set = HostPortSet.from_dict(branch_row.port_set_json)
            except Exception:
                port_set = None

        container_liveness = None
        if runtime is not None:
            container_name = build_branch_container_name(server_id, branch_name, runtime.id)
            try:
                rc, out = await self.docker_runner(
                    ["inspect", "-f", "{{.State.Running}}", container_name]
                )
                container_liveness = rc == 0 and str(out).strip().lower() == "true"
            except Exception:
                container_liveness = None

        if (
            runtime is not None
            and getattr(runtime, "status", None) in ("starting", "running")
            and container_liveness is False
            and self.session_factory is not None
        ):
            async with self.session_factory() as session:
                healed_ids = await reconcile_stale_branch_runtimes(
                    session,
                    server_id=server_id,
                    docker_runner=self.docker_runner,
                    branch_service=self.branch_service,
                    server_roots={server_id: resolved_root} if resolved_root else None,
                )
                if healed_ids:
                    await session.commit()
                    refreshed_rt = await session.get(ServerRuntimeModel, runtime.id)
                    if refreshed_rt is not None:
                        runtime = refreshed_rt
                    res_br = await session.execute(
                        select(ServerBranchModel).where(
                            ServerBranchModel.server_id == server_id,
                            ServerBranchModel.name == branch_name,
                        )
                    )
                    refreshed_br = res_br.scalars().first()
                    if refreshed_br is not None:
                        branch_row = refreshed_br

        if (
            runtime is not None
            and getattr(runtime, "status", None) == "starting"
            and container_liveness is True
        ):
            # Promote "starting" -> "running" only after current-boot readiness.
            # The readiness probe is shared with proactive reconciliation; this
            # read path is an on-demand trigger for the same convergence.
            try:
                cname = build_branch_container_name(server_id, branch_name, runtime.id)
                if await _check_branch_boot_ready(
                    self.docker_runner,
                    cname,
                    getattr(runtime, "started_at", None),
                ):
                    if self.session_factory is not None:
                        async with self.session_factory() as session:
                            rt_upd = await session.get(ServerRuntimeModel, runtime.id)
                            if rt_upd is not None and rt_upd.status == "starting":
                                rt_upd.status = "running"
                                runtime = rt_upd
                            res_br = await session.execute(
                                select(ServerBranchModel).where(
                                    ServerBranchModel.server_id == server_id,
                                    ServerBranchModel.name == branch_name,
                                )
                            )
                            br_upd = res_br.scalars().first()
                            if br_upd is not None and br_upd.runtime_status == "starting":
                                br_upd.runtime_status = "running"
                                branch_row = br_upd
                            await session.commit()
                    else:
                        runtime.status = "running"
            except Exception:
                pass

        worktree_locked = None
        worktree_lock_reason = None
        if resolved_root:
            try:
                info = await asyncio.to_thread(
                    self.branch_service.get_branch, server_id, resolved_root, branch_name
                )
                if info is not None:
                    worktree_locked = bool(info.worktree_locked)
                    worktree_lock_reason = info.worktree_lock_reason
            except Exception:
                worktree_locked = None
                worktree_lock_reason = None

        # Never fall back to stale branch_row.runtime_status when runtime is None.
        status = getattr(runtime, "status", None) if runtime is not None else None

        active_commit_sha = None
        if runtime is not None:
            active_commit_sha = getattr(runtime, "commit_id", None)
        if active_commit_sha is None and branch_row is not None:
            active_commit_sha = getattr(branch_row, "active_commit_sha", None)

        data_template_id = None
        if runtime is not None:
            data_template_id = getattr(runtime, "data_template_id", None)
        if data_template_id is None and branch_row is not None:
            data_template_id = getattr(branch_row, "active_data_template_id", None)

        allow_public_test_join = False
        if runtime is not None:
            allow_public_test_join = bool(getattr(runtime, "allow_public_test_join", False))

        container_provisioned = bool(
            runtime is not None
            and getattr(runtime, "status", None) in _PROVISIONED_BRANCH_STATUSES
        )
        container_name = (
            build_branch_container_name(server_id, branch_name, runtime.id)
            if container_provisioned and runtime is not None
            else None
        )

        inspect_info: dict[str, Any] = {}
        if container_name:
            with contextlib.suppress(Exception):
                import json as _json

                from app.modules.server.infrastructure.providers.docker import (
                    parse_container_runtime_inspect,
                )

                rc_insp, out_insp = await self.docker_runner(["inspect", container_name])
                if rc_insp == 0 and out_insp:
                    parsed_insp = _json.loads(str(out_insp).strip())
                    if isinstance(parsed_insp, list) and parsed_insp:
                        parsed_insp = parsed_insp[0]
                    if isinstance(parsed_insp, dict):
                        inspect_info = parse_container_runtime_inspect(parsed_insp)

        return {
            "server_id": server_id,
            "branch_name": branch_name,
            "runtime_status": status,
            "pid": inspect_info.get("pid"),
            "internal_ip": inspect_info.get("internal_ip") or None,
            "container_id": inspect_info.get("container_id")
            or getattr(runtime, "container_id", None),
            "java_version": inspect_info.get("java_version"),
            "uptime_seconds": float(inspect_info.get("uptime_seconds") or 0.0),
            "restart_count": int(inspect_info.get("restart_count") or 0),
            "started_at": inspect_info.get("started_at"),
            "container_provisioned": container_provisioned,
            "container_name": container_name,
            "runtime_id": getattr(runtime, "id", None) if runtime is not None else None,
            "active_commit_sha": active_commit_sha,
            "data_template_id": data_template_id,
            "allow_public_test_join": allow_public_test_join,
            "container_liveness": container_liveness,
            "port_set": port_set.to_dict() if port_set is not None else None,
            "worktree_locked": worktree_locked,
            "worktree_lock_reason": worktree_lock_reason,
        }

    async def get_branch_console_logs(
        self,
        server_id: str,
        branch_name: str,
        *,
        tail: int | None = 200,
    ) -> dict[str, Any]:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        runtime = None
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                res = await session.execute(
                    _select(ServerRuntimeModel)
                    .where(
                        ServerRuntimeModel.server_id == server_id,
                        ServerRuntimeModel.branch_name == branch_name,
                        ServerRuntimeModel.status.in_(_PROVISIONED_BRANCH_STATUSES),
                        (ServerRuntimeModel.container_id.is_(None))
                        | (~ServerRuntimeModel.container_id.like("onx-test-%")),
                    )
                    .order_by(ServerRuntimeModel.started_at.desc())
                )
                runtime = res.scalars().first()
                if runtime is None:
                    br_res = await session.execute(
                        _select(ServerBranchModel).where(
                            ServerBranchModel.server_id == server_id,
                            ServerBranchModel.name == branch_name,
                        )
                    )
                    br = br_res.scalars().first()
                    if br is not None and br.active_runtime_id:
                        cand = await session.get(ServerRuntimeModel, br.active_runtime_id)
                        if cand is not None and cand.status in ("starting", "running", "stopped"):
                            runtime = cand
        if runtime is None:
            raise NotFoundError(f"No provisioned runtime for branch '{branch_name}'")
        runtime_id_val = runtime.id
        container_name = build_branch_container_name(server_id, branch_name, runtime.id)
        args = ["logs", "--tail", str(tail) if tail is not None else "all"]
        is_active = getattr(runtime, "status", None) in ("starting", "running")
        since_dt: _dt.datetime | None = None
        if tail is None or is_active:
            from app.modules.server.infrastructure.signal_detection import (
                filter_lines_since,
                format_rfc3339_utc,
                parse_rfc3339_timestamp,
            )

            if is_active:
                with contextlib.suppress(Exception):
                    rc_st, out_st = await self.docker_runner(
                        ["inspect", "-f", "{{.State.StartedAt}}", container_name]
                    )
                    if rc_st == 0 and out_st:
                        since_dt = parse_rfc3339_timestamp(str(out_st).strip())
            if since_dt is None and runtime.started_at:
                since_dt = _as_utc(runtime.started_at)
            if since_dt is not None:
                args.extend(["--timestamps", "--since", format_rfc3339_utc(since_dt)])
        rc, out = await self.docker_runner([*args, container_name])
        if rc != 0:
            raise InfrastructureError(
                f"Failed to read container logs for branch '{branch_name}'"
            )
        lines = out.splitlines() if out else []
        if since_dt is not None:
            lines = filter_lines_since(lines, since_dt)
        return {
            "server_id": server_id,
            "branch_name": branch_name,
            "runtime_id": runtime_id_val,
            "container_name": container_name,
            "lines": lines,
        }

    async def send_branch_console_command(
        self,
        server_id: str,
        branch_name: str,
        command: str,
    ) -> dict[str, Any]:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        cmd = str(command or "").strip().lstrip("/")
        if not cmd or any(ch in cmd for ch in ("\r", "\n", "\x00")):
            raise ValidationError("Invalid console command", field="command")
        runtime = None
        if self.session_factory is not None:
            async with self.session_factory() as session:
                from sqlalchemy import select as _select

                res = await session.execute(
                    _select(ServerRuntimeModel).where(
                        ServerRuntimeModel.server_id == server_id,
                        ServerRuntimeModel.branch_name == branch_name,
                        ServerRuntimeModel.status.in_(("starting", "running")),
                        (ServerRuntimeModel.container_id.is_(None))
                        | (~ServerRuntimeModel.container_id.like("onx-test-%")),
                    )
                )
                runtime = res.scalars().first()
        if runtime is None:
            raise NotFoundError(f"No active runtime for branch '{branch_name}'")

        port_set = None
        if getattr(runtime, "port_set_json", None):
            try:
                port_set = HostPortSet.from_dict(runtime.port_set_json)
            except Exception:
                port_set = None
        rcon_port = port_set.rcon_port if port_set is not None else None
        if rcon_port is None:
            raise ValidationError("RCON port unavailable", field="rcon_port")

        rcon_password = self._resolve_rcon_password(runtime)

        creds = ("127.0.0.1", rcon_port, rcon_password)
        try:
            if self.rcon_client_factory is not None:
                client = self.rcon_client_factory(*creds)
                try:
                    await client.connect()
                    output = await client.send_command(cmd)
                finally:
                    with contextlib.suppress(Exception):
                        await client.close()
            else:
                cached = self._rcon_clients.get(runtime.id)
                while cached is not None and cached[0] != creds:
                    await self._close_rcon_client(runtime.id)
                    cached = self._rcon_clients.get(runtime.id)
                if cached is None:
                    persistent = PersistentRCONClient(
                        *creds, timeout=5.0, max_retries=2, retry_delay=0.2
                    )
                    cached = (creds, persistent)
                    self._rcon_clients[runtime.id] = cached
                    self._rcon_client_servers[runtime.id] = server_id
                try:
                    output = await cached[1].send_command(cmd)
                except Exception:
                    if self._rcon_clients.get(runtime.id) is cached:
                        await self._close_rcon_client(runtime.id)
                    raise
        except RCONDeliveryUnknownError as exc:
            raise InfrastructureError(
                exc.operator_message, retryable=False, details={"delivery": "unknown"}
            ) from exc
        except Exception as exc:
            raise InfrastructureError(
                "Failed to dispatch RCON command to branch runtime"
            ) from exc
        return {
            "server_id": server_id,
            "branch_name": branch_name,
            "runtime_id": runtime.id,
            "command": cmd,
            "output": output,
        }

    def _resolve_rcon_password(self, runtime: Any) -> str:
        rid = getattr(runtime, "id", None)
        if rid is not None:
            creds = self._rcon_credentials.get(rid)
            if creds is not None:
                return creds[2]
        return read_branch_rcon_password(runtime)
