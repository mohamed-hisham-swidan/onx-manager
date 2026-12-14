from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import random
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.command_bus import Command, CommandResult, Middleware

logger = logging.getLogger(__name__)

# Task identity matters: ContextVars are also copied into new async tasks.
_held_leases: ContextVar[dict[str, tuple[asyncio.Task[Any], LeaseToken]] | None] = ContextVar(
    "_held_leases", default=None
)
_EFFECT_TOKEN_PREFIX = "effect:"
_effect_tasks: dict[str, asyncio.Task[Any]] = {}


def _assert_repo_lock_order() -> None:
    """Global lock order is lifecycle -> repo; a held repo lease forbids this."""
    from app.modules.versioning.application.repo_lease import assert_no_repo_lease_held

    assert_no_repo_lease_held()


@dataclass
class LeaseToken:
    server_id: str
    owner_token: str
    holder: str
    reentrant: bool = False
    _lost: bool = False
    _root: LeaseToken | None = None

    @property
    def is_lost(self) -> bool:
        return (self._root or self)._lost

    def invalidate(self) -> None:
        (self._root or self)._lost = True


class ServerLifecycleLockTimeoutError(Exception):
    def __init__(self, server_id: str, holder: str | None = None) -> None:
        self.server_id = server_id
        self.holder = holder
        super().__init__(f"Timed out waiting for lifecycle lease on server {server_id}")


class LifecycleRecoveryRequiredError(Exception):
    def __init__(self, server_id: str) -> None:
        self.server_id = server_id
        super().__init__(
            f"Server {server_id} requires lifecycle recovery before another mutation"
        )


def inherited_lifecycle_token(server_id: str) -> LeaseToken | None:
    """For explicit delegation by a caller that joins its worker before releasing."""
    entry = (_held_leases.get() or {}).get(server_id)
    return entry[1] if entry else None


class ServerLifecycleLeaseManager:
    DEFAULT_TTL_SECONDS: float = 90.0
    DEFAULT_WAIT_TIMEOUT_SECONDS: float = 60.0
    HEARTBEAT_INTERVAL_SECONDS: float = 25.0
    MAX_RENEW_RETRIES: int = 3

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
    ) -> None:
        self._session_factory = session_factory

    def _get_session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is not None:
            return self._session_factory
        from app.core.persistence.db import database

        return database.session_factory

    async def _ensure_table(self, session: AsyncSession) -> None:
        """Create server_lifecycle_leases table if missing (e.g. unmigrated test fixtures)."""
        ddl = text(
            "CREATE TABLE IF NOT EXISTS server_lifecycle_leases ("
            "server_id VARCHAR(36) PRIMARY KEY, "
            "holder VARCHAR(128), "
            "owner_token VARCHAR(64), "
            "acquired_at TIMESTAMP, "
            "expires_at TIMESTAMP, "
            "updated_at TIMESTAMP NOT NULL"
            ")"
        )
        try:
            await session.execute(ddl)
            await session.commit()
        except Exception as exc:
            logger.debug("Table check/creation error: %s", exc)
            await session.rollback()

    async def reconcile_expired_effect_leases(self) -> None:
        async with self._get_session_factory()() as session:
            ids = (await session.execute(text(
                "SELECT server_id FROM server_lifecycle_leases WHERE owner_token LIKE 'effect:%'"
            ))).scalars().all()
        for server_id in ids:
            await self.reconcile_expired_effect_lease(server_id)

    async def reconcile_expired_effect_lease(self, server_id: str) -> bool:
        """A failed observation leaves the effect fence intact."""
        try:
            async with self._get_session_factory()() as session:
                row = (await session.execute(text(
                    "SELECT holder, owner_token, expires_at FROM server_lifecycle_leases "
                    "WHERE server_id = :sid AND owner_token LIKE 'effect:%'"
                ), {"sid": server_id})).first()
                if not row:
                    return False
                holder, owner, expiry = row
                expired_at = datetime.fromisoformat(expiry) if isinstance(expiry, str) else expiry
                if not expired_at or not owner.startswith(_EFFECT_TOKEN_PREFIX):
                    return False
                if expired_at.tzinfo is None:
                    expired_at = expired_at.replace(tzinfo=UTC)
                task = _effect_tasks.get(owner)
                age = datetime.now(UTC) - expired_at
                if (task and not task.done()) or age < timedelta(seconds=10):
                    return False
                await self._check_recovery_journals(server_id)
                if not await self._sync_docker_state(session, server_id):
                    return False
                await self._check_recovery_journals(server_id)
                result = await session.execute(text(
                    "DELETE FROM server_lifecycle_leases WHERE server_id = :sid "
                    "AND owner_token = :owner AND expires_at = :expiry"
                ), {"sid": server_id, "owner": owner, "expiry": expiry})
                if cast(CursorResult[Any], result).rowcount != 1:
                    return False
                await session.commit()
        except Exception as exc:
            logger.warning("Keeping lifecycle fence for %s: %s", server_id, type(exc).__name__)
            return False
        logger.warning(
            "Reconciled expired lifecycle effect",
            extra={"server_id": server_id, "holder": holder, "expired_at": expired_at.isoformat()},
        )
        return True

    async def _check_recovery_journals(self, server_id: str) -> None:
        from app.core.host_state import resolve_host_state_layout, validate_server_segment
        from app.modules.versioning.infrastructure.directory_swap import (
            PHASE_SWAP_COMPLETED,
            PHASE_SWAP_ROLLED_BACK,
            DirectorySwapJournal,
        )
        from app.modules.versioning.infrastructure.refresh_journal import (
            TERMINAL_PHASES,
            RefreshJournalRepository,
            assert_no_unresolved_refresh,
        )

        layout = resolve_host_state_layout()
        directory = layout.journal / validate_server_segment(server_id)
        repository = RefreshJournalRepository(layout, session_factory=self._get_session_factory())
        try:
            await assert_no_unresolved_refresh(server_id, repository=repository)
            disk = repository._read_json(server_id)
            if disk and disk.phase not in TERMINAL_PHASES:
                raise LifecycleRecoveryRequiredError(server_id)
        finally:
            repository.close()
        fence = directory / "recovery-required.json"
        if directory.is_symlink() or fence.exists() or fence.is_symlink():
            raise LifecycleRecoveryRequiredError(server_id)
        if directory.exists():
            for path in directory.iterdir():
                if path.name in ("swap.json", "swap-rollback.json") or path.match("restore-*.json"):
                    rec = DirectorySwapJournal(path).read()
                    if not rec or rec.server_id != server_id or rec.phase not in (
                        PHASE_SWAP_COMPLETED, PHASE_SWAP_ROLLED_BACK
                    ):
                        raise LifecycleRecoveryRequiredError(server_id)

    @staticmethod
    async def _sync_docker_state(session: AsyncSession, server_id: str) -> bool:
        from app.modules.server.infrastructure.models import ServerModel
        from app.modules.server.infrastructure.providers import provider_factory
        from app.modules.server.infrastructure.providers.base import (
            ServerHandle,
            ServerRuntimeStatus,
        )
        from app.modules.server.infrastructure.providers.docker import DockerProvider

        model = await session.get(ServerModel, server_id)
        if not model or model.provider != "docker" or model.status not in (
            "starting", "running", "stopping", "stopped", "crashed"
        ):
            return False
        provider = provider_factory.get("docker")
        if not isinstance(provider, DockerProvider):
            return False
        handle = ServerHandle("docker", server_id, str(model.external_id or ""))
        status, identity, epoch = await provider._observe_runtime(handle, require_settled=True)
        if not identity and handle.external_id and status == ServerRuntimeStatus.STOPPED:
            status, identity, epoch = await provider._observe_runtime(
                ServerHandle("docker", server_id, ""), require_settled=True
            )
        if status == ServerRuntimeStatus.RUNNING:
            started = datetime.fromisoformat(epoch)
            model.status = "running"
            model.external_id = identity
            model.deployment_start_time = int(started.timestamp())
            model.running_start_time = started.timestamp()
        elif status in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR):
            model.status = "stopped" if status == ServerRuntimeStatus.STOPPED else "crashed"
            model.external_id = ""
            model.deployment_pid = None
            model.deployment_start_time = None
            model.running_start_time = None
        else:
            return False
        await session.flush()
        return True

    async def try_acquire(
        self,
        server_id: str,
        *,
        holder: str,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        _protect_effect: bool = False,
    ) -> LeaseToken | None:
        """Atomically acquire an unheld or expired lease row for `server_id`."""
        _assert_repo_lock_order()
        from app.core.persistence.db import write_transaction

        factory = self._get_session_factory()
        for attempt in range(2):
            try:
                async with write_transaction(factory.kw["bind"]) as session:
                    now = datetime.now(UTC)
                    expires_at = now + timedelta(seconds=ttl_seconds)
                    dialect_name = session.dialect.name

                    if dialect_name == "sqlite":
                        now_param: Any = now.isoformat()
                        exp_param: Any = expires_at.isoformat()
                        await session.execute(
                            text(
                                "INSERT OR IGNORE INTO server_lifecycle_leases "
                                "(server_id, updated_at) VALUES (:sid, :now)"
                            ),
                            {"sid": server_id, "now": now_param},
                        )
                        res = await session.execute(
                            text(
                                "SELECT holder, owner_token, expires_at "
                                "FROM server_lifecycle_leases WHERE server_id = :sid"
                            ),
                            {"sid": server_id},
                        )
                    else:
                        now_param = now
                        exp_param = expires_at
                        await session.execute(
                            text(
                                "INSERT INTO server_lifecycle_leases (server_id, updated_at) "
                                "VALUES (:sid, :now) ON CONFLICT (server_id) DO NOTHING"
                            ),
                            {"sid": server_id, "now": now_param},
                        )
                        res = await session.execute(
                            text(
                                "SELECT holder, owner_token, expires_at "
                                "FROM server_lifecycle_leases WHERE server_id = :sid FOR UPDATE"
                            ),
                            {"sid": server_id},
                        )

                    row = res.fetchone()
                    if row is None:
                        current_holder, current_owner, current_expires = None, None, None
                    else:
                        current_holder, current_owner, current_expires = row

                    if current_expires is not None:
                        if isinstance(current_expires, str):
                            try:
                                current_expires = datetime.fromisoformat(current_expires)
                            except Exception:
                                current_expires = None
                        if current_expires is not None:
                            if current_expires.tzinfo is None:
                                current_expires = current_expires.replace(tzinfo=UTC)
                            else:
                                current_expires = current_expires.astimezone(UTC)

                    expired = current_expires is None or current_expires <= now
                    if expired and current_owner and current_owner.startswith(_EFFECT_TOKEN_PREFIX):
                        raise LifecycleRecoveryRequiredError(server_id)
                    is_free = current_owner is None or expired

                    if is_free:
                        token_val = uuid.uuid4().hex
                        if _protect_effect:
                            token_val = _EFFECT_TOKEN_PREFIX + token_val
                        await session.execute(
                            text(
                                "UPDATE server_lifecycle_leases "
                                "SET holder = :holder, owner_token = :token, "
                                "acquired_at = :now, expires_at = :exp, updated_at = :now "
                                "WHERE server_id = :sid"
                            ),
                            {
                                "holder": holder,
                                "token": token_val,
                                "now": now_param,
                                "exp": exp_param,
                                "sid": server_id,
                            },
                        )
                        return LeaseToken(
                            server_id=server_id,
                            owner_token=token_val,
                            holder=holder,
                            reentrant=False,
                        )

                    return None
            except LifecycleRecoveryRequiredError:
                if attempt == 0 and await self.reconcile_expired_effect_lease(server_id):
                    continue
                raise
            except OperationalError as exc:
                if attempt == 0 and "no such table" in str(exc).lower():
                    async with factory() as setup:
                        await self._ensure_table(setup)
                    continue
                raise
        return None

    async def _renew(self, token: LeaseToken, ttl_seconds: float) -> bool:
        """Renew expires_at on held lease."""
        factory = self._get_session_factory()
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=ttl_seconds)
        async with factory() as session:
            try:
                conn = await session.connection()
                is_sqlite = conn.dialect.name == "sqlite"
                res = await session.execute(
                    text(
                        "UPDATE server_lifecycle_leases "
                        "SET expires_at = :exp, updated_at = :now "
                        "WHERE server_id = :sid AND owner_token = :tok "
                        "AND expires_at > :now"
                    ),
                    {
                        "exp": expires_at.isoformat() if is_sqlite else expires_at,
                        "now": now.isoformat() if is_sqlite else now,
                        "sid": token.server_id,
                        "tok": token.owner_token,
                    },
                )
                await session.commit()
                return (cast(CursorResult[Any], res).rowcount or 0) > 0
            except Exception as exc:
                await session.rollback()
                logger.debug("Lease renewal failed for %s: %s", token.server_id, exc)
                return False

    async def has_active_lease(self, server_id: str) -> bool:
        """Return True if a lifecycle lease or recovery fence is currently held."""
        now = datetime.now(UTC)
        try:
            async with self._get_session_factory()() as session:
                conn = await session.connection()
                row = await session.execute(
                    text(
                        "SELECT 1 FROM server_lifecycle_leases "
                        "WHERE server_id = :sid AND owner_token IS NOT NULL "
                        "AND (expires_at > :now OR owner_token LIKE 'effect:%')"
                    ),
                    {
                        "sid": server_id,
                        "now": now.isoformat() if conn.dialect.name == "sqlite" else now,
                    },
                )
                return row.scalar_one_or_none() == 1
        except OperationalError as exc:
            if "no such table" in str(exc).lower():
                return False
            raise

    async def assert_current(self, token: LeaseToken) -> None:
        """Recheck the durable fence before committing a lifecycle transition."""
        if not token.is_lost:
            async with self._get_session_factory()() as session:
                conn = await session.connection()
                now = datetime.now(UTC)
                row = await session.execute(
                    text(
                        "SELECT 1 FROM server_lifecycle_leases "
                        "WHERE server_id = :sid AND owner_token = :tok AND expires_at > :now"
                    ),
                    {
                        "sid": token.server_id,
                        "tok": token.owner_token,
                        "now": now.isoformat() if conn.dialect.name == "sqlite" else now,
                    },
                )
                if row.scalar_one_or_none() == 1:
                    return
        token.invalidate()
        raise LifecycleRecoveryRequiredError(token.server_id)

    async def _retain_for_recovery(self, token: LeaseToken) -> None:
        """Expire ownership without freeing the durable effect fence."""
        async with self._get_session_factory()() as session:
            conn = await session.connection()
            now = datetime.now(UTC)
            await session.execute(
                text(
                    "UPDATE server_lifecycle_leases SET expires_at = :now, updated_at = :now "
                    "WHERE server_id = :sid AND owner_token = :tok"
                ),
                {
                    "sid": token.server_id,
                    "tok": token.owner_token,
                    "now": now.isoformat() if conn.dialect.name == "sqlite" else now,
                },
            )
            await session.commit()

    @asynccontextmanager
    async def adopt(self, token: LeaseToken) -> AsyncIterator[None]:
        """Bind an explicitly delegated, still-live lease to a joined worker task."""
        task = asyncio.current_task()
        assert task is not None
        await self.assert_current(token)
        held = dict(_held_leases.get() or {})
        held[token.server_id] = (task, token)
        reset = _held_leases.set(held)
        try:
            yield
            await self.assert_current(token)
        except (asyncio.CancelledError, LifecycleRecoveryRequiredError):
            token.invalidate()
            raise
        finally:
            _held_leases.reset(reset)

    async def release(self, token: LeaseToken) -> bool:
        """Release lease row iff server_id and owner_token match."""
        if token.reentrant:
            return True
        factory = self._get_session_factory()
        now = datetime.now(UTC)
        async with factory() as session:
            try:
                conn = await session.connection()
                is_sqlite = conn.dialect.name == "sqlite"
                res = await session.execute(
                    text(
                        "UPDATE server_lifecycle_leases "
                        "SET holder = NULL, owner_token = NULL, acquired_at = NULL, "
                        "expires_at = NULL, updated_at = :now "
                        "WHERE server_id = :sid AND owner_token = :tok"
                    ),
                    {
                        "now": now.isoformat() if is_sqlite else now,
                        "sid": token.server_id,
                        "tok": token.owner_token,
                    },
                )
                await session.commit()
                return (cast(CursorResult[Any], res).rowcount or 0) > 0
            except Exception as exc:
                await session.rollback()
                logger.debug("Lease release failed for %s: %s", token.server_id, exc)
                return False

    async def _heartbeat_loop(
        self, token: LeaseToken, ttl_seconds: float, interval_seconds: float
    ) -> None:
        while True:
            try:
                await asyncio.sleep(interval_seconds)
            except asyncio.CancelledError:
                break

            renewed = False
            for attempt in range(1 + self.MAX_RENEW_RETRIES):
                try:
                    renewed = await self._renew(token, ttl_seconds)
                    if renewed:
                        break
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.debug(
                        "Lease renewal attempt %d failed for %s: %s",
                        attempt + 1,
                        token.server_id,
                        exc,
                    )

                if attempt < self.MAX_RENEW_RETRIES:
                    backoff = 0.05 * random.uniform(0.8, 1.2)
                    try:
                        await asyncio.sleep(backoff)
                    except asyncio.CancelledError:
                        return

            if not renewed:
                logger.error(
                    "Lease heartbeat renewal permanently failed for server %s; marking lease lost",
                    token.server_id,
                )
                token.invalidate()
                break

    @asynccontextmanager
    async def acquire(
        self,
        server_id: str,
        *,
        holder: str,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT_SECONDS,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
    ) -> AsyncIterator[LeaseToken]:
        """Acquire per-server lease with jittered polling, ContextVar reentrancy, and renewal."""
        # 1. ContextVar reentrancy check. Re-entering lifecycle while already
        # holding it is legal even when a repo lease is also held; only a new
        # lifecycle acquisition must obey lifecycle -> repo ordering.
        task = asyncio.current_task()
        assert task is not None
        current_held = _held_leases.get() or {}
        inherited = current_held.get(server_id)
        if inherited and inherited[0] is task:
            root = inherited[1]
            await self.assert_current(root)
            yield LeaseToken(
                server_id=server_id,
                owner_token=root.owner_token,
                holder=holder,
                reentrant=True,
                _root=root,
            )
            return

        _assert_repo_lock_order()
        # 2. Polling acquisition
        token: LeaseToken | None = None
        if wait_timeout <= 0:
            token = await self.try_acquire(
                server_id, holder=holder, ttl_seconds=ttl_seconds, _protect_effect=True
            )
            if token is None:
                raise ServerLifecycleLockTimeoutError(server_id, holder)
        else:
            deadline = time.monotonic() + wait_timeout
            backoff = 0.1
            while True:
                token = await self.try_acquire(
                    server_id, holder=holder, ttl_seconds=ttl_seconds, _protect_effect=True
                )
                if token is not None:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ServerLifecycleLockTimeoutError(server_id, holder)
                jittered = backoff * random.uniform(0.8, 1.2)
                sleep_time = min(jittered, remaining)
                await asyncio.sleep(sleep_time)
                backoff = min(backoff * 1.5, 0.5)

        # 3. Register held lease in ContextVar and spawn heartbeat
        _effect_tasks[token.owner_token] = task
        new_held = dict(current_held)
        new_held[server_id] = (task, token)
        reset_tok = _held_leases.set(new_held)

        heartbeat_task = asyncio.create_task(
            self._heartbeat_loop(
                token, ttl_seconds, min(self.HEARTBEAT_INTERVAL_SECONDS, ttl_seconds / 3)
            )
        )

        try:
            yield token
            await self.assert_current(token)
        except (asyncio.CancelledError, LifecycleRecoveryRequiredError):
            token.invalidate()
            raise
        finally:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
            try:
                if token.is_lost:
                    await asyncio.shield(self._retain_for_recovery(token))
                else:
                    await asyncio.shield(self.release(token))
            finally:
                _effect_tasks.pop(token.owner_token, None)
                _held_leases.reset(reset_tok)


_global_lease_manager: ServerLifecycleLeaseManager | None = None


def get_lifecycle_lease_manager() -> ServerLifecycleLeaseManager:
    global _global_lease_manager
    if _global_lease_manager is None:
        _global_lease_manager = ServerLifecycleLeaseManager()
    return _global_lease_manager


def set_lifecycle_lease_manager(manager: ServerLifecycleLeaseManager | None) -> None:
    global _global_lease_manager
    _global_lease_manager = manager


class ServerLifecycleLockMiddleware(Middleware):
    LOCKED_COMMAND_NAMES = {
        "StartServerCommand",
        "StopServerCommand",
        "RestartServerCommand",
        "DeleteServerCommand",
        "RetryProvisioningCommand",
        "RefreshServerCommand",
        "RollbackRefreshCommand",
        "ConfirmUpgradeCommand",
        "ReleaseRefreshPinsCommand",
    }

    def __init__(self, manager: ServerLifecycleLeaseManager | None = None) -> None:
        self._manager = manager

    @property
    def manager(self) -> ServerLifecycleLeaseManager:
        if self._manager is None:
            self._manager = get_lifecycle_lease_manager()
        return self._manager

    async def __call__(
        self,
        command: Command,
        next_middleware: Any,
    ) -> CommandResult:
        cmd_name = command.__class__.__name__
        server_id_attr = getattr(command, "server_id", None)
        if cmd_name in self.LOCKED_COMMAND_NAMES and server_id_attr:
            server_id = str(server_id_attr)
            holder = f"{cmd_name}:{os.getpid()}"
            try:
                async with self.manager.acquire(
                    server_id, holder=holder, wait_timeout=60.0
                ):
                    return await next_middleware(command)
            except LifecycleRecoveryRequiredError as exc:
                return CommandResult(
                    success=False, error=str(exc), error_code="RECOVERY_REQUIRED"
                )
            except ServerLifecycleLockTimeoutError:
                logger.warning(
                    "Timed out waiting for lifecycle lock on server %s for %s",
                    server_id,
                    cmd_name,
                )
                return CommandResult(
                    success=False,
                    error="Another lifecycle operation is already in progress for this server",
                    error_code="OPERATION_CONCURRENCY_CONFLICT",
                )
        return await next_middleware(command)
