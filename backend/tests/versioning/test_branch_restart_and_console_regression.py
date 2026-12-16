from __future__ import annotations

import asyncio
import datetime as dt
import os
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.persistence.base import Base
from app.modules.versioning.infrastructure import branch_runtime_service as brs
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    reconcile_stale_branch_runtimes,
)
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerRuntimeModel,
)


async def _make_session_factory() -> tuple[async_sessionmaker[AsyncSession], object]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return async_sessionmaker(engine, expire_on_commit=False), engine


@pytest.mark.asyncio
async def test_reconcile_ignores_previous_boot_finished_at_during_resume() -> None:
    """Reproduces the exact restart race: FinishedAt (14:41:33) < started_at (14:41:41)."""
    sf, engine = await _make_session_factory()
    try:
        prev_finished = dt.datetime(2026, 12, 15, 14, 41, 33, tzinfo=dt.UTC)
        new_started = dt.datetime(2026, 12, 15, 14, 41, 41, tzinfo=dt.UTC)

        async with sf() as session:
            session.add(
                ServerBranchModel(
                    id="br-1",
                    server_id="srv-1",
                    name="test",
                    runtime_status="starting",
                    active_runtime_id="rt-1",
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-1",
                    server_id="srv-1",
                    commit_id="commit-1",
                    branch_name="test",
                    status="starting",
                    container_id="cid-1234",
                    started_at=new_started,
                )
            )
            await session.commit()

        async def fake_docker(args: list[str]) -> tuple[int, str]:
            if args[:1] == ["inspect"]:
                return 0, f"false|143|false|exited|{prev_finished.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            return 0, ""

        async with sf() as session:
            healed = await reconcile_stale_branch_runtimes(
                session, server_id="srv-1", docker_runner=fake_docker
            )
            await session.commit()
            rt = await session.get(ServerRuntimeModel, "rt-1")
            br = (
                await session.execute(
                    select(ServerBranchModel).where(ServerBranchModel.id == "br-1")
                )
            ).scalar_one()

        assert healed == []
        assert rt is not None and rt.status == "starting"
        assert br.runtime_status == "starting"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_skips_starting_runtime_while_branch_start_is_in_flight() -> None:
    """Reconciler must not reap a starting runtime while `_branch_starts` holds the server."""
    sf, engine = await _make_session_factory()
    try:
        started = dt.datetime(2026, 12, 15, 14, 41, 41, tzinfo=dt.UTC)
        async with sf() as session:
            session.add(
                ServerRuntimeModel(
                    id="rt-2",
                    server_id="srv-inflight",
                    commit_id="commit-2",
                    branch_name="test",
                    status="starting",
                    container_id="cid-9999",
                    started_at=started,
                )
            )
            await session.commit()

        docker_called = False

        async def fake_docker(args: list[str]) -> tuple[int, str]:
            nonlocal docker_called
            docker_called = True
            return 0, "false|143|false|exited|2026-12-15T14:41:45Z"

        brs._branch_starts["srv-inflight"] = asyncio.Event()
        try:
            async with sf() as session:
                healed = await reconcile_stale_branch_runtimes(
                    session, server_id="srv-inflight", docker_runner=fake_docker
                )
                rt = await session.get(ServerRuntimeModel, "rt-2")
        finally:
            brs._branch_starts.pop("srv-inflight", None)

        assert healed == []
        assert docker_called is False
        assert rt is not None and rt.status == "starting"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_does_not_clobber_newer_active_runtime_on_same_branch() -> None:
    """Reaping an old dead runtime must not overwrite branch status for a newer active runtime."""
    sf, engine = await _make_session_factory()
    try:
        started = dt.datetime(2026, 12, 15, 14, 0, 0, tzinfo=dt.UTC)
        finished = dt.datetime(2026, 12, 15, 14, 5, 0, tzinfo=dt.UTC)
        async with sf() as session:
            session.add(
                ServerBranchModel(
                    id="br-2",
                    server_id="srv-2",
                    name="test",
                    runtime_status="running",
                    active_runtime_id="rt-new",
                )
            )
            session.add(
                ServerRuntimeModel(
                    id="rt-old",
                    server_id="srv-2",
                    commit_id="commit-3",
                    branch_name="test",
                    status="running",
                    container_id="cid-old",
                    started_at=started,
                )
            )
            await session.commit()

        async def fake_docker(args: list[str]) -> tuple[int, str]:
            if args[:1] == ["inspect"]:
                return 0, f"false|137|false|exited|{finished.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            return 0, ""

        async with sf() as session:
            healed = await reconcile_stale_branch_runtimes(
                session, server_id="srv-2", docker_runner=fake_docker
            )
            await session.commit()
            br = (
                await session.execute(
                    select(ServerBranchModel).where(ServerBranchModel.id == "br-2")
                )
            ).scalar_one()

        assert healed == ["rt-old"]
        assert br.runtime_status == "running"
        assert br.active_runtime_id == "rt-new"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_get_branch_console_logs_filters_previous_boot_lines_for_active_runtime() -> None:
    """Active branch runtimes must scope `docker logs --tail 200` to current boot StartedAt."""
    if os.name != "posix":
        pytest.skip("POSIX only")
    sf, engine = await _make_session_factory()
    try:
        boot_time = dt.datetime(2026, 12, 15, 14, 30, 15, tzinfo=dt.UTC)
        async with sf() as session:
            session.add(
                ServerRuntimeModel(
                    id="rt-logs",
                    server_id="srv-logs",
                    commit_id="commit-4",
                    branch_name="test",
                    status="starting",
                    container_id="cid-logs",
                    started_at=boot_time,
                )
            )
            await session.commit()

        seen_cmds: list[list[str]] = []

        async def fake_docker(args: list[str]) -> tuple[int, str]:
            seen_cmds.append(list(args))
            if args[:1] == ["inspect"]:
                return 0, "2026-12-15T14:30:15.000000000Z"
            if args[:1] == ["logs"]:
                return (
                    0,
                    "\n".join(
                        [
                            "2026-12-15T06:56:41.100000000Z [06:56:41 INFO]: Thread RCON Client shutting down",
                            "2026-12-15T14:30:16.000000000Z Starting org.bukkit.craftbukkit.Main",
                        ]
                    ),
                )
            return 0, ""

        svc = BranchRuntimeService(
            layout=MagicMock(),
            branch_service=MagicMock(),
            clean_export_service=MagicMock(),
            session_factory=sf,
            docker_runner=fake_docker,
        )
        res = await svc.get_branch_console_logs("srv-logs", "test", tail=200)

        log_cmd = next(cmd for cmd in seen_cmds if cmd[:1] == ["logs"])
        assert "--since" in log_cmd
        assert "--timestamps" in log_cmd
        assert len(res["lines"]) == 1
        assert "Starting org.bukkit.craftbukkit.Main" in res["lines"][0]
        assert not any("06:56:41" in line for line in res["lines"])
    finally:
        await engine.dispose()
