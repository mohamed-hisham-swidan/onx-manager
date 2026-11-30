from __future__ import annotations

import logging
from datetime import UTC, datetime

from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.identity import IDENTITY
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.health.domain.aggregate import HealthStatus
from app.modules.health.domain.events import (
    CrashClassifiedEvent,
    IntegrityCheckFailedEvent,
    RuntimeHealthSignalEvent,
)
from app.modules.health.domain.value_objects import (
    HealthSignal,
    HealthStatusEnum,
    HealthTrend,
    SignalSeverity,
)
from app.modules.health.infrastructure.health_calculator import SignalHealthCalculator
from app.modules.health.infrastructure.repository import SQLHealthRepository
from app.modules.server.domain.events import ServerStartedEvent, ServerStoppedEvent

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.health.signal_handler")


class HealthSignalHandler(EventHandler):
    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._calculator = SignalHealthCalculator()

    async def handle(self, event: DomainEvent) -> None:
        if isinstance(event, RuntimeHealthSignalEvent):
            await self._handle_signal(event)
        elif isinstance(event, IntegrityCheckFailedEvent):
            await self._handle_integrity_failure(event)
        elif isinstance(event, CrashClassifiedEvent):
            await self._handle_crash_classified(event)
        elif isinstance(event, ServerStartedEvent):
            await self._handle_server_started(event)
        elif isinstance(event, ServerStoppedEvent):
            await self._handle_server_stopped(event)

    async def _handle_server_started(self, event: ServerStartedEvent) -> None:
        async with UnitOfWork(self._event_bus) as uow:
            repo = SQLHealthRepository(uow.session)
            if not await repo.exists_server(event.server_id):
                return

            status = await repo.get(event.server_id)
            if status is None:
                status = HealthStatus.create(event.server_id)

            was_unhealthy = status.classification in (
                HealthStatusEnum.WARNING,
                HealthStatusEnum.CRITICAL,
                HealthStatusEnum.BROKEN,
            )
            status.update(
                new_classification=HealthStatusEnum.HEALTHY,
                contributing_factors=["Server started cleanly"],
                trend=HealthTrend.IMPROVING if was_unhealthy else HealthTrend.STABLE,
                confidence=1.0,
            )

            await repo.save(status)
            if status.classification != status.previous_classification:
                await repo.append_timeline(status.to_timeline_entry())
            for domain_event in status.collect_events():
                uow.add_event(domain_event)
            await uow.commit()

    async def _handle_server_stopped(self, event: ServerStoppedEvent) -> None:
        async with UnitOfWork(self._event_bus) as uow:
            repo = SQLHealthRepository(uow.session)
            if not await repo.exists_server(event.server_id):
                return

            status = await repo.get(event.server_id)
            if status is None:
                return
            if status.classification not in (
                HealthStatusEnum.WARNING,
                HealthStatusEnum.CRITICAL,
                HealthStatusEnum.BROKEN,
            ):
                return

            status.update(
                new_classification=HealthStatusEnum.PENDING,
                contributing_factors=["Server stopped cleanly"],
                trend=HealthTrend.STABLE,
                confidence=0.0,
            )

            await repo.save(status)
            if status.classification != status.previous_classification:
                await repo.append_timeline(status.to_timeline_entry())
            for domain_event in status.collect_events():
                uow.add_event(domain_event)
            await uow.commit()

    async def _handle_signal(self, event: RuntimeHealthSignalEvent) -> None:
        signal = HealthSignal(
            server_id=event.server_id,
            signal_type=event.signal_type,
            severity=SignalSeverity(event.severity),
            value=event.value,
            details=event.details or {},
            timestamp=datetime.now(UTC),
        )
        await self._recompute(event.server_id, [signal])

    async def _handle_integrity_failure(self, event: IntegrityCheckFailedEvent) -> None:
        signal = HealthSignal(
            server_id=event.server_id,
            signal_type=f"integrity:{event.check_name}",
            severity=SignalSeverity(event.severity),
            value=event.detail,
            details={"check_name": event.check_name, "scope": event.scope},
            timestamp=datetime.now(UTC),
        )
        await self._recompute(event.server_id, [signal])

    async def _handle_crash_classified(self, event: CrashClassifiedEvent) -> None:
        signal = HealthSignal(
            server_id=event.server_id,
            signal_type="crash",
            severity=SignalSeverity.CRITICAL,
            value=event.failure_code,
            details={
                "failure_code": event.failure_code,
                "confidence": event.confidence,
                "summary": event.summary,
            },
            timestamp=datetime.now(UTC),
        )
        await self._recompute(event.server_id, [signal])

    async def _recompute(self, server_id: str, new_signals: list[HealthSignal]) -> None:
        async with UnitOfWork(self._event_bus) as uow:
            repo = SQLHealthRepository(uow.session)
            if not await repo.exists_server(server_id):
                logger.debug(
                    "Ignoring health signal for non-existent/deleted server %s",
                    server_id,
                )
                return

            status = await repo.get(server_id)
            if status is None:
                status = HealthStatus.create(server_id)

            timeline = await repo.get_timeline(server_id, limit=50)
            historical_signals = self._extract_signals_from_timeline(timeline) if timeline else []

            all_signals = historical_signals + new_signals
            new_classification, factors, confidence, trend = await self._calculator.compute(
                current_status=status.classification,
                signals=all_signals,
            )

            status.update(
                new_classification=new_classification,
                contributing_factors=factors,
                trend=HealthTrend(trend),
                confidence=confidence,
            )

            await repo.save(status)
            if new_classification != status.previous_classification:
                await repo.append_timeline(status.to_timeline_entry())
            for event in status.collect_events():
                uow.add_event(event)
            await uow.commit()

    def _extract_signals_from_timeline(self, timeline: list) -> list[HealthSignal]:
        signals: list[HealthSignal] = []
        for entry in timeline:
            for factor in entry.contributing_factors:
                signals.append(
                    HealthSignal(
                        server_id=entry.server_id,
                        signal_type="timeline",
                        severity=SignalSeverity.INFO,
                        value=factor,
                        timestamp=entry.timestamp,
                    )
                )
        return signals
