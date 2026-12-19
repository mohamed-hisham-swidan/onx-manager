"""Unified startup-timeout resolution: server override else live default.

Covers ``core.settings_store.effective_startup_timeout``, the widened
30..1800 upgrade-gate validation, the legacy p55 settings read/write path,
the health-gate factory, and the rollback operation-timeout ceiling.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core import settings_store
from app.core.exceptions import ValidationError
from app.core.settings_store import effective_startup_timeout
from app.modules.operations.domain.enums import OperationType
from app.modules.versioning.application.upgrade_health_gate import (
    DEFAULT_HEALTH_GATE_BOOT_TIMEOUT_SECONDS,
    MAX_HEALTH_GATE_BOOT_TIMEOUT_SECONDS,
    MIN_HEALTH_GATE_BOOT_TIMEOUT_SECONDS,
    validate_health_gate_timeout,
)


class TestEffectiveStartupTimeout:
    def test_constants_match_unified_range(self) -> None:
        assert DEFAULT_HEALTH_GATE_BOOT_TIMEOUT_SECONDS == 400
        assert MIN_HEALTH_GATE_BOOT_TIMEOUT_SECONDS == 30
        assert MAX_HEALTH_GATE_BOOT_TIMEOUT_SECONDS == 1800
        assert settings_store.get_live_settings().server_startup_timeout_seconds == 400

    @pytest.mark.parametrize("override", [30, 90, 300, 450, 600, 1800])
    def test_server_override_is_authoritative(self, override: int) -> None:
        assert effective_startup_timeout(override) == override

    def test_unset_or_zero_falls_back_to_live_default(self) -> None:
        assert effective_startup_timeout(None) == 400
        assert effective_startup_timeout(0) == 400

    def test_live_default_is_read_from_settings_store(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            settings_store, "_live", SimpleNamespace(server_startup_timeout_seconds=321)
        )
        assert effective_startup_timeout(None) == 321
        assert effective_startup_timeout(0) == 321
        assert effective_startup_timeout(450) == 450


class TestValidateHealthGateTimeout:
    @pytest.mark.parametrize("value", [30, 31, 299, 300, 450, 900, 901, 1799, 1800])
    def test_accepts_unified_range_inclusive(self, value: int) -> None:
        assert validate_health_gate_timeout(value) == value

    @pytest.mark.parametrize(
        "value",
        [29, 0, -1, 1801, 7200, True, False, "600", 600.0, None],
    )
    def test_rejects_out_of_range_and_non_int(self, value: Any) -> None:
        with pytest.raises(ValidationError):
            validate_health_gate_timeout(value)


class TestP55SchemaBounds:
    def test_schema_accepts_unified_range(self) -> None:
        from app.api.v1.schemas.modpacks_upgrades import ServerP55SettingsUpdateRequest

        for ok in (30, 299, 901, 1800):
            body = ServerP55SettingsUpdateRequest(health_gate_boot_timeout_seconds=ok)
            assert body.health_gate_boot_timeout_seconds == ok

    @pytest.mark.parametrize("bad", [29, 1801])
    def test_schema_rejects_outside_range(self, bad: int) -> None:
        from app.api.v1.schemas.modpacks_upgrades import ServerP55SettingsUpdateRequest

        with pytest.raises(PydanticValidationError):
            ServerP55SettingsUpdateRequest(health_gate_boot_timeout_seconds=bad)


def _fake_server_row(**overrides: Any) -> SimpleNamespace:
    row: dict[str, Any] = {
        "id": "srv-unified",
        "startup_timeout_seconds": None,
        "health_gate_boot_timeout_seconds": 300,
        "install_optional_server_files": True,
        "allow_experimental_paper_builds": False,
        "download_host_allowlist_json": None,
    }
    row.update(overrides)
    return SimpleNamespace(**row)


class TestP55SettingsResponseUnifiedRead:
    def test_unset_startup_falls_back_to_600_not_legacy_column(self) -> None:
        from app.api.v1.routers.modpacks_upgrades import _p55_settings_response

        resp = _p55_settings_response(_fake_server_row())  # type: ignore[arg-type]
        assert resp.health_gate_boot_timeout_seconds == 400

    def test_startup_override_wins_and_legacy_column_is_ignored(self) -> None:
        from app.api.v1.routers.modpacks_upgrades import _p55_settings_response

        resp = _p55_settings_response(
            _fake_server_row(
                startup_timeout_seconds=450,
                health_gate_boot_timeout_seconds=900,
            )
        )  # type: ignore[arg-type]
        assert resp.health_gate_boot_timeout_seconds == 450

        resp_max = _p55_settings_response(
            _fake_server_row(
                startup_timeout_seconds=1800,
                health_gate_boot_timeout_seconds=30,
            )
        )  # type: ignore[arg-type]
        assert resp_max.health_gate_boot_timeout_seconds == 1800


class TestHealthGateFactoryUnifiedTimeout:
    def test_gate_uses_startup_override_else_600(self, tmp_path: Any) -> None:
        from app.api.v1.routers.modpacks_upgrades import build_p55_upgrade_health_gate

        root = tmp_path / "srv"
        root.mkdir(parents=True, exist_ok=True)
        upgrade = SimpleNamespace(server_id="srv-unified", target_mc="1.21.1")

        def _server(**kw: Any) -> SimpleNamespace:
            base: dict[str, Any] = {
                "id": "srv-unified",
                "root_path": str(root),
                "primary_world": "world",
                "deployment_port": 25599,
                "port": 25599,
                "startup_timeout_seconds": None,
                "health_gate_boot_timeout_seconds": 300,
                "runtime": SimpleNamespace(external_id="onx-srv-unified"),
            }
            base.update(kw)
            return SimpleNamespace(**base)

        gate = build_p55_upgrade_health_gate(
            upgrade, _server(), verify_public_network=False  # type: ignore[arg-type]
        )
        assert gate is not None
        assert gate._boot_timeout_seconds == 400

        gate_custom = build_p55_upgrade_health_gate(
            upgrade,
            _server(startup_timeout_seconds=1800, health_gate_boot_timeout_seconds=30),
            verify_public_network=False,  # type: ignore[arg-type]
        )
        assert gate_custom is not None
        assert gate_custom._boot_timeout_seconds == 1800


class _CaptureAbortError(Exception):
    pass


@pytest.mark.skipif(os.name != "posix", reason="rollback endpoint is POSIX-only")
class TestRollbackOperationTimeoutCeiling:
    """``rollback_server_upgrade`` sizes its operation as
    ``max(requested or 900, effective_boot + 300)``."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("startup", "legacy", "requested", "expected"),
        [
            (None, 1800, None, 900),  # boot falls back to 600 -> max(900, 900)
            (600, 300, None, 900),
            (450, 900, 60, 750),  # boot 450 -> 750 beats the request floor
            (1800, 30, None, 2100),
            (600, 300, 2000, 2000),  # explicit request still wins when larger
        ],
    )
    async def test_rollback_op_timeout_uses_effective_boot(
        self,
        tmp_path: Any,
        monkeypatch: pytest.MonkeyPatch,
        startup: int | None,
        legacy: int,
        requested: int | None,
        expected: int,
    ) -> None:
        from app.api.v1.routers import modpacks_upgrades as router_mod
        from app.api.v1.schemas.modpacks_upgrades import RollbackUpgradeRequest
        from app.core.event_bus import EventBus
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.models import ServerModel
        from tests.helpers import seed_server

        server_id = "srv-rb-timeout"
        await seed_server(server_id, "RB Timeout", tmp_path / server_id, port=25565)
        async with database.session_factory() as session:
            row = await session.get(ServerModel, server_id)
            assert row is not None
            row.startup_timeout_seconds = startup
            row.health_gate_boot_timeout_seconds = legacy
            await session.commit()

        captured: dict[str, Any] = {}

        class _FakeOpService:
            executor = SimpleNamespace(has_live_task=lambda _op_id: False)

            async def create_operation(self, **kwargs: Any) -> Any:
                captured.update(kwargs)
                raise _CaptureAbortError

        upgrade_row = SimpleNamespace(
            server_id=server_id, status="confirmed", operation_id=None
        )

        class _Repo:
            async def get(self, _upgrade_id: str) -> Any:
                return upgrade_row

        monkeypatch.setattr(
            router_mod, "get_operation_service", lambda _bus: _FakeOpService()
        )

        with pytest.raises(_CaptureAbortError):
            await router_mod.rollback_server_upgrade(
                server_id,
                "upg-rb-timeout",
                SimpleNamespace(status_code=200),  # type: ignore[arg-type]
                EventBus(),
                SimpleNamespace(_upgrade_repo=_Repo()),  # type: ignore[arg-type]
                lambda _sid: None,  # type: ignore[arg-type]
                {"user_id": "u-operator"},
                RollbackUpgradeRequest(timeout_seconds=requested),
            )

        assert captured["type"] == OperationType.ROLLBACK_UPGRADE.value
        assert captured["timeout_seconds"] == expected
