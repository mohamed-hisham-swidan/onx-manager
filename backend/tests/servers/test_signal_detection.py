"""Unit tests for boot signal detection timeout formatting."""

from __future__ import annotations

import pytest

from app.modules.server.infrastructure.signal_detection import (
    DEFAULT_BOOT_MARKERS,
    poll_boot_signals,
)

pytestmark = pytest.mark.no_isolated_db


@pytest.mark.asyncio
async def test_poll_boot_signals_timeout_formats_markers_cleanly() -> None:
    async def _alive() -> bool:
        return True

    async def _empty_logs() -> str:
        return "[13:22:23 INFO]: [MavenLibraryResolver] Downloading ..."

    res = await poll_boot_signals(
        timeout=0.01,
        poll_interval=0.005,
        markers=DEFAULT_BOOT_MARKERS,
        liveness_check=_alive,
        get_logs=_empty_logs,
    )

    assert res.passed is False
    assert res.failure_reason is not None
    assert "no 'Done (' found in logs" in res.failure_reason
    assert "('Done (',)" not in res.failure_reason


@pytest.mark.asyncio
async def test_poll_boot_signals_timeout_formats_multiple_markers_cleanly() -> None:
    async def _alive() -> bool:
        return True

    async def _empty_logs() -> str:
        return ""

    res = await poll_boot_signals(
        timeout=0.01,
        poll_interval=0.005,
        markers=("Done (", "Listening on /"),
        liveness_check=_alive,
        get_logs=_empty_logs,
    )

    assert res.passed is False
    assert res.failure_reason == (
        "Server did not complete boot within 0s "
        "(no 'Done (', 'Listening on /' found in logs)"
    )
