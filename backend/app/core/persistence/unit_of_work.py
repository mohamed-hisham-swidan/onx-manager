from __future__ import annotations

import contextlib
import inspect
import logging
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.event_bus import DeadLetterEntry, DomainEvent, EventBus
from app.core.persistence.base import BaseRepository
from app.core.persistence.db import database

logger = logging.getLogger(__name__)


class UnitOfWork:
    def __init__(self, event_bus: EventBus | None = None) -> None:
        self._session: AsyncSession | None = None
        self._event_bus = event_bus
        self._events: list[DomainEvent] = []
        self._repositories: dict[str, BaseRepository[Any]] = {}
        self._cleanups: list[Callable[[], Any]] = []

    @property
    def session(self) -> AsyncSession:
        if self._session is None:
            raise RuntimeError("UnitOfWork not started. Use 'async with'.")
        return self._session

    def _get_or_create_repo(self, key: str, model: type[Any]) -> BaseRepository[Any]:
        if key not in self._repositories:
            self._repositories[key] = BaseRepository(self.session, model)
        return self._repositories[key]

    def defer_cleanup(self, fn: Callable[[], Any]) -> None:
        self._cleanups.append(fn)

    async def __aenter__(self) -> UnitOfWork:
        self._session = await database.session_factory().__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        try:
            if exc_type is not None:
                await self.rollback()
            else:
                await self.commit()
        finally:
            if self._session:
                await self._session.close()

    def add_event(self, event: DomainEvent) -> None:
        self._events.append(event)

    async def commit(self) -> None:
        if self._session:
            await self._session.commit()
        self._cleanups.clear()
        if not self._event_bus:
            return

        events, self._events = self._events, []
        for event in events:
            try:
                await self._event_bus.publish(event)
            except Exception as exc:
                # The write already committed. Do not replay a potentially
                # partially delivered event or report the write as failed.
                error_type = type(exc).__name__
                self._event_bus._dead_letter_queue.append(
                    DeadLetterEntry(event=event, error=f"post_commit_publish_failed:{error_type}")
                )
                logger.error(
                    "Post-commit publish failed: event_type=%s correlation_id=%s error_type=%s",
                    event.event_type,
                    getattr(event, "correlation_id", ""),
                    error_type,
                )

    async def rollback(self) -> None:
        if self._session:
            await self._session.rollback()
        self._events.clear()
        for fn in reversed(self._cleanups):
            with contextlib.suppress(Exception):
                res = fn()
                if inspect.isawaitable(res):
                    await res
        self._cleanups.clear()
