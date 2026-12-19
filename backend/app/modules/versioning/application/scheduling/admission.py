"""Admission gate for branch runtimes.

Serializes admission across worker processes on one host, reaps stale
legacy reservation rows, and checks earmarked resource headroom inside
one database transaction holding a cross-process global lock.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.exceptions import (
    BranchConcurrencyLimitError,
    BranchRuntimeActiveError,
    DuplicatePortSetError,
    InsufficientResourcesError,
    NotFoundError,
    PortAllocationExhaustedError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.modules.versioning.infrastructure.models import (
    ServerAdmissionLeaseModel,
    ServerTestRunModel,
)

logger = logging.getLogger(__name__)


def _fetch_git_commit_projection(
    server_id: str, commit_sha: str, server_root: str | None
) -> tuple[str, dict[str, Any]]:
    """Return ``(subject, manifest)`` for a commit from Git, empty on failure."""
    if not server_root:
        return "", {}
    try:
        from app.core.host_state import resolve_host_state_layout
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_commit_identity import (
            commit_subject_from_runner,
            lockfile_identity_from_runner,
            manifest_dict,
        )

        layout = resolve_host_state_layout()
        runner = GitBranchService(layout).open_runner(server_id, server_root)
        subject = commit_subject_from_runner(runner, commit_sha)
        loader_id, mc_version = lockfile_identity_from_runner(runner, commit_sha)
        return subject, manifest_dict(loader_id, mc_version)
    except Exception:  # noqa: BLE001 - projection falls back to stored server identity
        return "", {}

LEASE_ROW_ID = 1
GLOBAL_CAP_DEFAULT = 3
STALE_TIMEOUT_HOURS_DEFAULT = 6.0
STALE_REAP_REASON = "stale reservation reaped"

_ACTIVE_STATUSES = (
    "PENDING",
    "BOOTING",
    "RUNNING",
)


async def _claim_global_lock(conn: Any, holder: str = "") -> None:
    """Serialize admission across worker processes on one host.

    Postgres-family: SELECT ... FOR UPDATE on the singleton sentinel row
    (in-repo precedent: refresh_token + auth repository row locks).
    SQLite: BEGIN IMMEDIATE up front, so a second worker blocks BEFORE reading
    (a deferred BEGIN would let it read stale state, then deadlock on write).
    Backend selected via ``conn.dialect.name``. Multi-HOST is out of scope (Stage G).
    The holder heartbeat is observability only; correctness needs just the lock.
    """
    if conn.dialect.name == "sqlite":
        present = await conn.execute(
            select(ServerAdmissionLeaseModel.id).where(
                ServerAdmissionLeaseModel.id == LEASE_ROW_ID
            )
        )
        missing = present.scalar_one_or_none() is None
    else:
        res = await conn.execute(
            select(ServerAdmissionLeaseModel).where(
                ServerAdmissionLeaseModel.id == LEASE_ROW_ID
            ).with_for_update()
        )
        missing = res.scalar_one_or_none() is None
    if missing:
        # Seed-if-absent: the migration seeds production databases; schemas
        # built via create_all (tests) start empty. Runs inside the claimed
        # lock, so concurrent seeders cannot duplicate the row.
        await conn.execute(
            ServerAdmissionLeaseModel.__table__.insert().values(
                id=LEASE_ROW_ID, holder=holder, acquired_at=datetime.now(UTC)
            )
        )
    else:
        await conn.execute(
            ServerAdmissionLeaseModel.__table__.update()
            .where(ServerAdmissionLeaseModel.__table__.c.id == LEASE_ROW_ID)
            .values(holder=holder, acquired_at=datetime.now(UTC))
        )


async def reap_stale_reservations(
    conn: Any,
    *,
    at: datetime | None = None,
    stale_hours: float | None = None,
    artifact_retention_hours: float | None = None,
) -> int:
    """Reaps phantom active reservations and prunes expired test artifacts.

    Invoked inside the admission transaction under global lock; can also be called
    directly by test maintenance commands or tests.
    """
    now = at or datetime.now(UTC)
    stale = stale_hours if stale_hours is not None else STALE_TIMEOUT_HOURS_DEFAULT
    run_tbl = ServerTestRunModel.__table__

    # 1. Stale reservations -> CANCELLED
    cutoff = now - timedelta(hours=stale)
    res = await conn.execute(
        run_tbl.update()
        .where(run_tbl.c.status.in_(_ACTIVE_STATUSES), run_tbl.c.created_at < cutoff)
        .values(status="CANCELLED", failure_reason=STALE_REAP_REASON)
    )
    reaped = res.rowcount

    # 2. Expired test artifacts -> delete directory + mark artifacts_purged = True
    try:
        from app.core.config import AppSettings

        settings = AppSettings()
        hours = (
            artifact_retention_hours
            if artifact_retention_hours is not None
            else getattr(settings, "test_artifact_retention_hours", 24)
        )
        art_cutoff = now - timedelta(hours=hours)

        art_stmt = (
            run_tbl.select()
            .where(
                run_tbl.c.status.in_(["FAILED", "CANCELLED"]),
                run_tbl.c.artifacts_purged.is_(False),
                run_tbl.c.created_at < art_cutoff,
            )
        )
        expired_rows = (await conn.execute(art_stmt)).mappings().all()
        if expired_rows:
            from app.modules.server.infrastructure.models import ServerModel
            from app.modules.versioning.domain.cleanup import TestCleanupPlan
            from app.modules.versioning.domain.paths import resolve_test_dir

            srv_tbl = ServerModel.__table__
            server_ids = {row["server_id"] for row in expired_rows}
            srv_stmt = srv_tbl.select().where(srv_tbl.c.id.in_(server_ids))
            srv_rows = {r["id"]: r for r in (await conn.execute(srv_stmt)).mappings().all()}

            expired_ids = []
            for row in expired_rows:
                s_id = row["server_id"]
                t_id = row["id"]
                srv = srv_rows.get(s_id)
                if not srv or not srv.get("root_path"):
                    logger.warning(
                        "Skipping artifact cleanup for test %s: "
                        "server %s missing or root_path is NULL; refusing to guess path",
                        t_id,
                        s_id,
                    )
                    expired_ids.append(t_id)
                    continue

                root_path = srv["root_path"]
                working_dir = srv.get("working_directory") or "."
                server_dir = (
                    os.path.join(root_path, working_dir)
                    if working_dir != "."
                    else root_path
                )

                try:
                    t_dir = resolve_test_dir(server_dir, t_id)
                    plan = TestCleanupPlan.create(
                        server_id=s_id,
                        test_id=t_id,
                        container_name=f"onx-test-{t_id}",
                        test_dir=t_dir,
                        server_dir=server_dir,
                        passed=False,
                        retention_hours=0.0,
                    )
                    if plan.purge_artifacts and t_dir.exists():
                        shutil.rmtree(t_dir, ignore_errors=True)
                except Exception as exc:
                    logger.warning("Failed pruning test artifact directory for %s: %s", t_id, exc)
                expired_ids.append(t_id)

            if expired_ids:
                await conn.execute(
                    run_tbl.update()
                    .where(run_tbl.c.id.in_(expired_ids))
                    .values(artifacts_purged=True)
                )
    except Exception as exc:
        logger.warning("Artifact pruning during lazy reap encountered error: %s", exc)

    return reaped


MAX_CONCURRENT_BRANCH_RUNS_LIMIT = 3
BRANCH_MEMORY_FLOOR_MB = 2048
LIGHTWEIGHT_BRANCH_MEMORY_FLOOR_MB = 1024
BRANCH_DEFAULT_MEMORY_MB = 4096
BRANCH_DEFAULT_CPU_CORES = 2
LIGHTWEIGHT_BRANCH_SERVER_TYPES = frozenset(
    {"vanilla", "velocity", "bungeecord", "waterfall", "proxy"}
)
_ACTIVE_RUNTIME_STATUSES = ("starting", "running")


def build_branch_limit_error(
    blocking_branches: Sequence[str],
    server_cap: int,
    active_count: int | None = None,
    *,
    server_id: str | None = None,
) -> BranchConcurrencyLimitError:
    """Build the actionable error for a server already at its active test-branch cap."""
    blocking = list(blocking_branches)
    if len(blocking) == 1:
        limit_msg = (
            f"Branch '{blocking[0]}' is already running "
            f"(limit: {server_cap} active test branch per server). "
            f"Stop '{blocking[0]}' first, then start this branch."
        )
    else:
        joined = ", ".join(f"'{b}'" for b in blocking)
        limit_msg = (
            f"Branches {joined} are already running "
            f"(limit: {server_cap} active test branches per server). "
            "Stop an active test branch first, then start this branch."
        )
    return BranchConcurrencyLimitError(
        limit_msg,
        details={
            "server_id": server_id,
            "active_count": len(blocking) if active_count is None else active_count,
            "limit": server_cap,
            "active_branches": blocking,
        },
    )


@dataclass(frozen=True)
class BranchAdmissionDecision:
    runtime_id: str
    server_id: str
    branch_name: str
    commit_sha: str
    memory_max_mb: int
    memory_min_mb: int
    cpu_cores: int
    pids_limit: int
    port_set: Any = None
    server_active_branch_count: int = 0
    server_branch_cap: int = 1


@dataclass
class BranchAdmissionRequest:
    server_id: str
    branch_name: str
    commit_sha: str
    server_type: str = "vanilla"
    runtime_id: str | None = None
    requested_memory_mb: int | None = None
    requested_cpu_cores: int | None = None
    max_concurrent_branch_runs: int | None = None
    port_set: Any = None
    allocate_ports: bool = False
    include_query: bool = False
    plugin_port_names: Sequence[str] = ()
    check_os_ports: bool = True
    data_template_id: str | None = None
    allow_public_test_join: bool = False
    export_path: str | None = None
    persist_runtime: bool = True
    now: Any = None


class RuntimeAdmissionScheduler:
    def __init__(
        self,
        engine: Any | None = None,
        *,
        headroom_probe: Callable[..., Any] | None = None,
    ) -> None:
        self._engine = engine
        self._headroom_probe = headroom_probe

    @staticmethod
    def resolve_branch_resources(
        *,
        server_type: str,
        server_memory_max_mb: int | None,
        requested_memory_mb: int | None = None,
        server_cpu_cores: int | None = None,
        requested_cpu_cores: int | None = None,
    ) -> tuple[int, int, int]:
        floor_mb = (
            LIGHTWEIGHT_BRANCH_MEMORY_FLOOR_MB
            if str(server_type).lower() in LIGHTWEIGHT_BRANCH_SERVER_TYPES
            else BRANCH_MEMORY_FLOOR_MB
        )
        if requested_memory_mb is not None:
            if requested_memory_mb < floor_mb:
                raise ValidationError(
                    f"Branch runtime requires at least {floor_mb} MB RAM "
                    f"for server type '{server_type}'",
                    field="memory_max_mb",
                    details={"floor_mb": floor_mb, "requested_mb": requested_memory_mb},
                )
            mem_max = requested_memory_mb
        else:
            if server_memory_max_mb is not None and int(server_memory_max_mb) > 0:
                mem_max = max(int(server_memory_max_mb), floor_mb)
            else:
                mem_max = BRANCH_DEFAULT_MEMORY_MB
        mem_min = min(1024, mem_max)
        if requested_cpu_cores is not None and int(requested_cpu_cores) > 0:
            cpu_cores = int(requested_cpu_cores)
        elif server_cpu_cores is not None and int(server_cpu_cores) > 0:
            cpu_cores = int(server_cpu_cores)
        else:
            cpu_cores = BRANCH_DEFAULT_CPU_CORES
        return mem_min, mem_max, cpu_cores

    async def admit_branch_runtime(
        self,
        *,
        server_id: str,
        branch_name: str,
        commit_sha: str,
        server_type: str = "vanilla",
        runtime_id: str | None = None,
        requested_memory_mb: int | None = None,
        requested_cpu_cores: int | None = None,
        max_concurrent_branch_runs: int | None = None,
        port_set: Any = None,
        allocate_ports: bool = False,
        include_query: bool = False,
        plugin_port_names: Sequence[str] = (),
        check_os_ports: bool = True,
        data_template_id: str | None = None,
        allow_public_test_join: bool = False,
        export_path: str | None = None,
        persist_runtime: bool = True,
        resume: bool = False,
        now: Any = None,
    ) -> BranchAdmissionDecision:
        if os.name != "posix":
            raise ServerModeVersioningDisabledError()
        if branch_name == "main":
            raise ValidationError(
                "Branch runtime engine only launches non-main branches",
                field="branch_name",
            )
        if max_concurrent_branch_runs is not None and not (
            1 <= int(max_concurrent_branch_runs) <= 3
        ):
            raise ValidationError(
                "max_concurrent_branch_runs must be between 1 and 3",
                field="max_concurrent_branch_runs",
            )

        from app.core.container_hardening import PIDS_LIMIT
        from app.core.persistence.db import database, write_transaction
        from app.core.resource_budget import ResourceBudgetService
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.versioning.infrastructure.models import (
            ServerBranchModel,
            ServerCommitModel,
            ServerRuntimeModel,
        )
        from app.modules.versioning.infrastructure.port_allocator import (
            allocate_port_set,
            validate_port_set_atomic,
        )
        from app.modules.versioning.infrastructure.resource_probe import (
            ResourcePreflightProbe,
        )

        eng = self._engine
        if eng is None:
            eng = database._engine
        if eng is None:
            raise RuntimeError("Database not initialized; cannot admit branch runtime")

        denied = (
            BranchRuntimeActiveError,
            BranchConcurrencyLimitError,
            DuplicatePortSetError,
            PortAllocationExhaustedError,
            InsufficientResourcesError,
            ValidationError,
        )
        async with ResourceBudgetService.admission_lock():
            at = now or datetime.now(UTC)
            async with write_transaction(eng, commit_on=denied) as conn:
                await _claim_global_lock(conn, holder=f"branch-admit:{server_id}:{branch_name}")
                await reap_stale_reservations(conn, at=at, stale_hours=STALE_TIMEOUT_HOURS_DEFAULT)

                srv_tbl = ServerModel.__table__
                srv_row = (
                    await conn.execute(srv_tbl.select().where(srv_tbl.c.id == server_id))
                ).mappings().first()
                if srv_row is None:
                    raise NotFoundError(f"Server '{server_id}' not found")
                srv = dict(srv_row)
                srv_type = srv.get("server_type") or server_type or "vanilla"
                override_cap = max_concurrent_branch_runs
                if override_cap is None:
                    override_cap = srv.get("max_concurrent_branch_runs")
                server_cap = min(
                    max(int(override_cap if override_cap is not None else 1), 1),
                    MAX_CONCURRENT_BRANCH_RUNS_LIMIT,
                )

                mem_min, mem_max, req_cores = self.resolve_branch_resources(
                    server_type=srv_type,
                    server_memory_max_mb=srv.get("memory_max_mb"),
                    requested_memory_mb=requested_memory_mb,
                    server_cpu_cores=srv.get("cpu_cores"),
                    requested_cpu_cores=requested_cpu_cores,
                )

                rt_tbl = ServerRuntimeModel.__table__
                active_runtimes = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            rt_tbl.select().where(
                                rt_tbl.c.status.in_(_ACTIVE_RUNTIME_STATUSES),
                                rt_tbl.c.branch_name.is_not(None),
                                rt_tbl.c.branch_name != "main",
                            )
                        )
                    ).mappings().all()
                ]
                server_branch_rows = [
                    r for r in active_runtimes if r["server_id"] == server_id
                ]

                # Same branch already active
                for r in server_branch_rows:
                    if r.get("branch_name") == branch_name:
                        raise BranchRuntimeActiveError(
                            f"Branch '{branch_name}' already has an active runtime",
                            details={
                                "server_id": server_id,
                                "branch_name": branch_name,
                                "active_runtime_id": r["id"],
                            },
                        )

                if len(server_branch_rows) >= server_cap:
                    blocking_branches = [
                        str(r.get("branch_name") or "unknown")
                        for r in server_branch_rows
                    ]
                    raise build_branch_limit_error(
                        blocking_branches,
                        server_cap,
                        len(server_branch_rows),
                        server_id=server_id,
                    )

                # Earmarked RAM/cores
                run_tbl = ServerTestRunModel.__table__
                test_runs = [
                    dict(r)
                    for r in (
                        await conn.execute(
                            run_tbl.select().where(
                                run_tbl.c.status.in_(("PENDING", "BOOTING", "RUNNING"))
                            )
                        )
                    ).mappings().all()
                ]
                earmarked_ram = 0
                earmarked_cores = 0
                for row in test_runs:
                    ram = row.get("reserved_ram_mb")
                    cores = row.get("reserved_cores")
                    if ram is None or cores is None:
                        legacy_ram, legacy_cores = (
                            ResourcePreflightProbe.calculate_required_resources(srv_type)
                        )
                        ram = legacy_ram if ram is None else ram
                        cores = legacy_cores if cores is None else cores
                        await conn.execute(
                            run_tbl.update()
                            .where(run_tbl.c.id == row["id"])
                            .values(reserved_ram_mb=ram, reserved_cores=cores)
                        )
                    earmarked_ram += int(ram or 0)
                    earmarked_cores += int(cores or 0)

                # starting branch runtimes earmark
                starting_branch_runtimes = [
                    r for r in active_runtimes if r.get("status") == "starting"
                ]
                server_ids_sb = {r["server_id"] for r in starting_branch_runtimes}
                srv_rows_sb: dict[str, Any] = {}
                if server_ids_sb:
                    srv_rows_sb = {
                        r["id"]: r
                        for r in (
                            await conn.execute(
                                srv_tbl.select().where(srv_tbl.c.id.in_(server_ids_sb))
                            )
                        ).mappings().all()
                    }
                for r in starting_branch_runtimes:
                    s = srv_rows_sb.get(r["server_id"])
                    mem = 4096
                    cores = 2
                    if s is not None:
                        if s.get("memory_max_mb"):
                            mem = int(s["memory_max_mb"])
                        if s.get("cpu_cores"):
                            cores = int(s["cpu_cores"])
                    earmarked_ram += mem
                    earmarked_cores += cores

                headroom = ResourcePreflightProbe.check_headroom(
                    srv_type, custom_floor_mb=mem_max, custom_floor_cores=req_cores
                )
                avail_ram_mb = getattr(headroom, "available_ram_mb", 0)
                avail_cores = getattr(headroom, "available_cores", 0)
                if (
                    earmarked_ram + mem_max > avail_ram_mb
                    or earmarked_cores + req_cores > avail_cores
                ):
                    earmark_note = (
                        f"; {earmarked_ram} MB RAM / "
                        f"{earmarked_cores} cores reserved by starting runs"
                        if earmarked_ram or earmarked_cores
                        else ""
                    )
                    raise InsufficientResourcesError(
                        message=(
                            f"Insufficient resources for branch runtime "
                            f"(needs {mem_max} MB RAM / {req_cores} cores; "
                            f"available {avail_ram_mb} MB RAM / {avail_cores} cores{earmark_note})"
                        ),
                        details={
                            "earmarked_ram_mb": earmarked_ram,
                            "required_ram_mb": mem_max,
                            "available_ram_mb": avail_ram_mb,
                            "earmarked_cores": earmarked_cores,
                            "required_cores": req_cores,
                            "available_cores": avail_cores,
                        },
                    )

                if self._headroom_probe is None:
                    await ResourceBudgetService.check_admission(
                        conn,
                        requested_ram_mb=mem_max,
                        requested_cpu_cores=float(req_cores),
                    )

                # Ports
                resolved_port_set = port_set
                if port_set is not None or allocate_ports:
                    from sqlalchemy.ext.asyncio import AsyncSession

                    async with AsyncSession(bind=conn) as p_session:
                        if allocate_ports:
                            resolved_port_set = await allocate_port_set(
                                p_session,
                                include_query=include_query,
                                plugin_port_names=plugin_port_names,
                                check_os_ports=check_os_ports,
                            )
                        else:
                            branch_tbl_ports = ServerBranchModel.__table__
                            own_branch = (
                                await p_session.execute(
                                    branch_tbl_ports.select()
                                    .where(
                                        branch_tbl_ports.c.server_id == server_id,
                                        branch_tbl_ports.c.name == branch_name,
                                    )
                                    .limit(1)
                                )
                            ).mappings().first()
                            try:
                                await validate_port_set_atomic(
                                    p_session,
                                    port_set,
                                    exclude_branch_id=(
                                        own_branch["id"] if own_branch is not None else None
                                    ),
                                    exclude_runtime_id=runtime_id,
                                    check_os_ports=check_os_ports,
                                )
                            except DuplicatePortSetError:
                                if not resume:
                                    raise
                                resolved_port_set = await allocate_port_set(
                                    p_session,
                                    include_query=port_set.query_port is not None,
                                    plugin_port_names=tuple(port_set.plugin_ports),
                                    check_os_ports=check_os_ports,
                                )

                rt_id = runtime_id or str(uuid.uuid4())

                if persist_runtime:
                    from app.modules.versioning.infrastructure.git_commit_identity import (
                        manifest_dict as _manifest_dict,
                    )

                    commit_tbl = ServerCommitModel.__table__
                    existing_commit = await conn.execute(
                        commit_tbl.select().where(commit_tbl.c.id == commit_sha)
                    )
                    if existing_commit.scalar_one_or_none() is None:
                        git_subject, git_manifest = await asyncio.to_thread(
                            _fetch_git_commit_projection,
                            server_id,
                            commit_sha,
                            srv.get("root_path"),
                        )
                        if not git_manifest:
                            stored_type = str(srv.get("server_type") or "")
                            stored_version = str(srv.get("minecraft_version") or "")
                            git_manifest = _manifest_dict(stored_type, stored_version)
                        await conn.execute(
                            commit_tbl.insert().values(
                                id=commit_sha,
                                server_id=server_id,
                                message=git_subject[:255],
                                manifest_json=git_manifest,
                                created_at=at,
                            )
                        )
                    port_val = resolved_port_set.game_port if resolved_port_set else None
                    port_set_json = (
                        resolved_port_set.to_dict() if resolved_port_set else None
                    )
                    values = {
                        "commit_id": commit_sha,
                        "port": port_val,
                        "status": "starting",
                        "started_at": at,
                        "port_set_json": port_set_json,
                        "allow_public_test_join": allow_public_test_join,
                    }
                    if resume:
                        updated = await conn.execute(
                            rt_tbl.update()
                            .where(
                                rt_tbl.c.id == rt_id,
                                rt_tbl.c.server_id == server_id,
                                rt_tbl.c.branch_name == branch_name,
                                rt_tbl.c.status.in_(("stopped", "crashed")),
                            )
                            .values(**values, stopped_at=None)
                        )
                        if updated.rowcount != 1:
                            raise NotFoundError("Stopped branch runtime no longer available")
                    else:
                        await conn.execute(
                            rt_tbl.insert().values(
                                **values,
                                id=rt_id,
                                server_id=server_id,
                                provider_type="docker",
                                created_at=at,
                                branch_name=branch_name,
                                data_template_id=data_template_id,
                                export_path=export_path,
                            )
                        )
                    branch_tbl = ServerBranchModel.__table__
                    await conn.execute(
                        branch_tbl.update()
                        .where(
                            branch_tbl.c.server_id == server_id,
                            branch_tbl.c.name == branch_name,
                        )
                        .values(
                            runtime_status="starting",
                            active_runtime_id=rt_id,
                            active_commit_sha=commit_sha,
                            active_data_template_id=data_template_id,
                            port_set_json=port_set_json,
                        )
                    )

        return BranchAdmissionDecision(
            runtime_id=rt_id,
            server_id=server_id,
            branch_name=branch_name,
            commit_sha=commit_sha,
            memory_max_mb=mem_max,
            memory_min_mb=mem_min,
            cpu_cores=req_cores,
            pids_limit=PIDS_LIMIT,
            port_set=resolved_port_set,
            server_active_branch_count=len(server_branch_rows),
            server_branch_cap=server_cap,
        )


async def admit_branch_runtime(*args: Any, **kwargs: Any) -> BranchAdmissionDecision:
    engine = kwargs.pop("engine", None)
    headroom_probe = kwargs.pop("headroom_probe", None)
    scheduler = RuntimeAdmissionScheduler(engine=engine, headroom_probe=headroom_probe)
    return await scheduler.admit_branch_runtime(*args, **kwargs)
