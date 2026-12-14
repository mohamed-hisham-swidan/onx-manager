from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import Engine, event
from sqlalchemy import create_engine as _create_engine
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)
from sqlalchemy.ext.asyncio import (
    create_async_engine as _create_async_engine,
)

from app.core.config import AppSettings

logger = logging.getLogger(__name__)


def set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


def create_engine(url: Any, **kwargs: Any) -> Engine:
    engine = _create_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine, "connect", set_sqlite_pragma)
    return engine


def create_async_engine(url: Any, **kwargs: Any) -> AsyncEngine:
    engine = _create_async_engine(url, **kwargs)
    if engine.dialect.name == "sqlite":
        event.listen(engine.sync_engine, "connect", set_sqlite_pragma)
    return engine


@asynccontextmanager
async def write_transaction(
    engine: AsyncEngine, *, commit_on: tuple[type[Exception], ...] = ()
) -> AsyncIterator[AsyncConnection]:
    """Take SQLite's writer slot before reading, without changing ORM autobegin."""
    async with engine.connect() as conn:
        sqlite = conn.dialect.name == "sqlite"
        if sqlite:
            await conn.execution_options(isolation_level="AUTOCOMMIT")
            for attempt in range(3):
                try:
                    await conn.exec_driver_sql("BEGIN IMMEDIATE")
                    break
                except OperationalError as exc:
                    code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
                    if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt == 2:
                        raise
                    await asyncio.sleep(0.025 * (2**attempt))
        else:
            await conn.begin()
        commit = False
        try:
            yield conn
            commit = True
        except commit_on:
            # Persist stale reservation cleanup even when admission is denied.
            commit = True
            raise
        finally:
            if sqlite:
                await conn.exec_driver_sql("COMMIT" if commit else "ROLLBACK")
            elif commit:
                await conn.commit()
            else:
                await conn.rollback()


async def prune_sqlite_orphans(engine: AsyncEngine) -> None:
    """Repair legacy violations using the schema's delete policy."""
    if engine.dialect.name != "sqlite":
        return
    counts: dict[tuple[str, str], int] = {}
    async with write_transaction(engine) as conn:
        quote = conn.dialect.identifier_preparer.quote_identifier
        await conn.exec_driver_sql("PRAGMA defer_foreign_keys=ON")
        while violations := (await conn.exec_driver_sql("PRAGMA foreign_key_check")).all():
            actions: dict[str, dict[int, tuple[str, str]]] = {}
            for table, rowid, parent, fk_id in violations:
                if rowid is None:
                    raise RuntimeError(f"Cannot repair foreign key without rowid in {table}")
                name = quote(table)
                if table not in actions:
                    keys = await conn.exec_driver_sql(f"PRAGMA foreign_key_list({name})")
                    actions[table] = {row[0]: (row[3], row[6]) for row in keys}
                column, action = actions[table][fk_id]
                if action == "SET NULL":
                    sql = f"UPDATE {name} SET {quote(column)} = NULL WHERE rowid = ?"
                else:
                    sql = f"DELETE FROM {name} WHERE rowid = ?"
                changed = await conn.exec_driver_sql(sql, (rowid,))
                if changed.rowcount:
                    key = (table, parent)
                    counts[key] = counts.get(key, 0) + changed.rowcount
    for (table, parent), count in counts.items():
        logger.warning("Repaired %d orphan rows in %s referencing %s", count, table, parent)


class DatabaseEngine:
    def __init__(self, settings: AppSettings | None = None) -> None:
        self._settings = settings or AppSettings()
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None

    @property
    def engine(self) -> AsyncEngine:
        if self._engine is None:
            raise RuntimeError("Database not initialized. Call init() first.")
        return self._engine

    @property
    def session_factory(self) -> async_sessionmaker[AsyncSession]:
        if self._session_factory is None:
            raise RuntimeError("Database not initialized. Call init() first.")
        return self._session_factory

    def init(self, settings: AppSettings | None = None) -> None:
        if settings:
            self._settings = settings

        kw: dict[str, Any] = {
            "echo": self._settings.database_echo,
        }
        if "sqlite" not in self._settings.database_url:
            kw["pool_size"] = 20
            kw["max_overflow"] = 10
            kw["pool_pre_ping"] = True
            self._engine = create_async_engine(self._settings.database_url, **kw)
        else:
            import shutil
            from pathlib import Path

            from sqlalchemy.engine.url import make_url

            from app.core.identity import IDENTITY

            kw["connect_args"] = {"timeout": 30.0, "check_same_thread": False}
            kw["pool_pre_ping"] = True
            effective_url = self._settings.database_url
            try:
                parsed_url = make_url(self._settings.database_url)
                if parsed_url.database and parsed_url.database != ":memory:":
                    target_path = Path(parsed_url.database)
                    if not target_path.is_absolute():
                        backend_dir = Path(__file__).resolve().parents[3]
                        target_path = (backend_dir / target_path).resolve()
                    db_dir = target_path.parent
                    db_dir.mkdir(parents=True, exist_ok=True)
                    if not target_path.is_file() or target_path.stat().st_size == 0:
                        legacy_candidates = [
                            db_dir / IDENTITY.db_filename_legacy,
                            db_dir.parent / IDENTITY.db_filename_legacy,
                        ]
                        for legacy_path in legacy_candidates:
                            if legacy_path.is_file() and legacy_path.stat().st_size > 0:
                                shutil.copy2(str(legacy_path), str(target_path))
                                break
                    posix_path = target_path.as_posix()
                    effective_url = f"{parsed_url.drivername}:///{posix_path}"
            except Exception:
                pass

            self._engine = create_async_engine(effective_url, **kw)

        if "sqlite" in self._settings.database_url:
            @event.listens_for(self._engine.sync_engine, "connect")
            def set_sqlite_journal(dbapi_connection: Any, _connection_record: Any) -> None:
                cursor = dbapi_connection.cursor()
                try:
                    cursor.execute("PRAGMA busy_timeout=30000")
                    cursor.execute("PRAGMA journal_mode=WAL")
                    cursor.execute("PRAGMA synchronous=NORMAL")
                finally:
                    cursor.close()

        self._session_factory = async_sessionmaker(
            bind=self._engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )

    async def close(self) -> None:
        if self._engine:
            await self._engine.dispose()
            self._engine = None
            self._session_factory = None

    async def get_session(self) -> AsyncGenerator[AsyncSession, None]:
        if self._session_factory is None:
            raise RuntimeError("Database not initialized")
        async with self._session_factory() as session:
            yield session


database = DatabaseEngine()


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async for session in database.get_session():
        yield session
