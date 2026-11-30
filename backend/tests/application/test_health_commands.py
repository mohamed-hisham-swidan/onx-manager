from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.modules.health.application import (
    EvaluateHealthCommand,
    EvaluateHealthHandler,
)
from app.modules.health.domain.aggregate import HealthStatus
from app.modules.health.domain.value_objects import HealthStatusEnum

pytestmark = pytest.mark.asyncio


def _mock_session():
    s = MagicMock()
    s.__aenter__ = AsyncMock(return_value=s)
    s.__aexit__ = AsyncMock()
    return s


def _prepare_db():
    old = database._session_factory
    database._session_factory = _mock_session()
    return old


def _restore_db(old):
    database._session_factory = old


class TestEvaluateHealthHandler:
    async def test_evaluate_new_server(self, event_bus: EventBus) -> None:
        handler = EvaluateHealthHandler(event_bus)
        mock_repo = AsyncMock()
        mock_repo.get = AsyncMock(return_value=None)
        mock_repo.save = AsyncMock()
        mock_repo.append_timeline = AsyncMock()

        old = _prepare_db()
        try:
            with patch(
                "app.modules.health.application.commands.evaluate_health.SQLHealthRepository",
                return_value=mock_repo,
            ):
                result = await handler.handle(EvaluateHealthCommand(server_id="srv_new_1"))
        finally:
            _restore_db(old)

        assert result.success
        assert result.data["server_id"] == "srv_new_1"

    async def test_evaluate_existing_healthy(self, event_bus: EventBus) -> None:
        handler = EvaluateHealthHandler(event_bus)
        status = HealthStatus.create("srv_existing")
        status.update(
            new_classification=HealthStatusEnum.HEALTHY,
            contributing_factors=["All checks passed"],
            confidence=0.95,
        )

        mock_repo = AsyncMock()
        mock_repo.get = AsyncMock(return_value=status)
        mock_repo.save = AsyncMock()
        mock_repo.append_timeline = AsyncMock()

        old = _prepare_db()
        try:
            with patch(
                "app.modules.health.application.commands.evaluate_health.SQLHealthRepository",
                return_value=mock_repo,
            ):
                result = await handler.handle(EvaluateHealthCommand(server_id="srv_existing"))
        finally:
            _restore_db(old)

        assert result.success
        assert result.data["status"] == "healthy"

    async def test_register_and_dispatch(
        self, command_bus: CommandBus, event_bus: EventBus
    ) -> None:
        command_bus.register(EvaluateHealthCommand, EvaluateHealthHandler(event_bus))
        mock_repo = AsyncMock()
        mock_repo.get = AsyncMock(return_value=None)
        mock_repo.save = AsyncMock()
        mock_repo.append_timeline = AsyncMock()

        old = _prepare_db()
        try:
            with patch(
                "app.modules.health.application.commands.evaluate_health.SQLHealthRepository",
                return_value=mock_repo,
            ):
                result = await command_bus.send(EvaluateHealthCommand(server_id="srv_cmd_test"))
        finally:
            _restore_db(old)

        assert result.success


class TestHealthSignalRecovery:
    async def test_server_started_clears_critical_health_status(self, event_bus: EventBus) -> None:
        from app.modules.health.application.event_handlers.health_signal_handler import (
            HealthSignalHandler,
        )
        from app.modules.server.domain.events import ServerStartedEvent

        handler = HealthSignalHandler(event_bus)
        status = HealthStatus.create("srv_recover_1")
        status.update(
            new_classification=HealthStatusEnum.CRITICAL,
            contributing_factors=["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
            confidence=0.9,
        )

        mock_repo = AsyncMock()
        mock_repo.exists_server = AsyncMock(return_value=True)
        mock_repo.get = AsyncMock(return_value=status)
        mock_repo.save = AsyncMock()
        mock_repo.append_timeline = AsyncMock()

        old = _prepare_db()
        try:
            with patch(
                "app.modules.health.application.event_handlers.health_signal_handler.SQLHealthRepository",
                return_value=mock_repo,
            ):
                await handler.handle(
                    ServerStartedEvent(server_id="srv_recover_1", pid=123, port=25565)
                )
        finally:
            _restore_db(old)

        assert status.classification == HealthStatusEnum.HEALTHY
        mock_repo.save.assert_awaited_once()
        mock_repo.append_timeline.assert_awaited_once()

    async def test_server_stopped_clears_critical_health_status(self, event_bus: EventBus) -> None:
        from app.modules.health.application.event_handlers.health_signal_handler import (
            HealthSignalHandler,
        )
        from app.modules.server.domain.events import ServerStoppedEvent

        handler = HealthSignalHandler(event_bus)
        status = HealthStatus.create("srv_recover_2")
        status.update(
            new_classification=HealthStatusEnum.CRITICAL,
            contributing_factors=["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
            confidence=0.9,
        )

        mock_repo = AsyncMock()
        mock_repo.exists_server = AsyncMock(return_value=True)
        mock_repo.get = AsyncMock(return_value=status)
        mock_repo.save = AsyncMock()
        mock_repo.append_timeline = AsyncMock()

        old = _prepare_db()
        try:
            with patch(
                "app.modules.health.application.event_handlers.health_signal_handler.SQLHealthRepository",
                return_value=mock_repo,
            ):
                await handler.handle(ServerStoppedEvent(server_id="srv_recover_2"))
        finally:
            _restore_db(old)

        assert status.classification == HealthStatusEnum.PENDING
        mock_repo.save.assert_awaited_once()
        mock_repo.append_timeline.assert_awaited_once()

    async def test_health_dashboard_reconciles_stale_critical_entries(self) -> None:
        from app.api.v1.routers.health import get_health_dashboard

        older = datetime.now(UTC) - timedelta(minutes=10)
        newer = datetime.now(UTC)

        stopped_status = HealthStatus(
            server_id="srv_stopped",
            classification=HealthStatusEnum.CRITICAL,
            contributing_factors=["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
            last_updated=older,
        )
        restarted_status = HealthStatus(
            server_id="srv_running",
            classification=HealthStatusEnum.CRITICAL,
            contributing_factors=["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
            last_updated=older,
        )
        crashed_status = HealthStatus(
            server_id="srv_crashed",
            classification=HealthStatusEnum.CRITICAL,
            contributing_factors=["Critical: crash=UNKNOWN_RUNTIME_FAILURE"],
            last_updated=newer,
        )

        mock_repo = AsyncMock()
        mock_repo.list_active = AsyncMock(
            return_value=[stopped_status, restarted_status, crashed_status]
        )

        session = _mock_session()
        exec_result = MagicMock()
        exec_result.all.return_value = [
            SimpleNamespace(id="srv_stopped", status="stopped", updated_at=newer),
            SimpleNamespace(id="srv_running", status="running", updated_at=newer),
            SimpleNamespace(id="srv_crashed", status="crashed", updated_at=older),
        ]
        session.execute = AsyncMock(return_value=exec_result)

        old = database._session_factory
        database._session_factory = MagicMock(return_value=session)
        try:
            with (
                patch(
                    "app.modules.health.infrastructure.repository.SQLHealthRepository",
                    return_value=mock_repo,
                ),
                patch(
                    "app.api.v1.routers.health.accessible_server_ids_for_user",
                    return_value=None,
                ),
            ):
                resp = await get_health_dashboard(current_user={"sub": "admin", "roles": ["admin"]})
        finally:
            database._session_factory = old

        assert resp.critical == 1
        assert resp.healthy == 1
        assert resp.pending == 1
        by_id = {entry.server_id: entry.status for entry in resp.servers}
        assert by_id["srv_stopped"] == "pending"
        assert by_id["srv_running"] == "healthy"
        assert by_id["srv_crashed"] == "critical"
