"""Loader-cache snapshot TTL, single-flight deduplication, and invalidation."""

from __future__ import annotations

import asyncio
import time

import pytest

from app.api.v1.routers import modpacks_upgrades as router
from app.api.v1.schemas.modpacks_upgrades import CacheUsageResponse, LecEntryResponse


def _entry(key: str) -> LecEntryResponse:
    return LecEntryResponse(
        lec_key=key,
        loader_id="paper",
        mc_version="1.21.1",
        loader_version="1",
        status="ready",
        size_bytes=10,
        file_count=2,
    )


def _usage() -> CacheUsageResponse:
    return CacheUsageResponse(loader_bytes=1, modpack_bytes=2, modpack_file_count=3)


@pytest.fixture(autouse=True)
def _reset_snapshot():
    router.invalidate_lec_cache_snapshot()
    yield
    router.invalidate_lec_cache_snapshot()


async def test_repeated_reads_hit_snapshot_instead_of_rescanning() -> None:
    calls = 0

    async def _compute():
        nonlocal calls
        calls += 1
        return [_entry("paper/1.21.1/1")], _usage()

    entries1, usage1 = await router._get_lec_snapshot("key-a", _compute)
    entries2, usage2 = await router._get_lec_snapshot("key-a", _compute)
    assert calls == 1
    assert entries1 == entries2
    assert usage1 == usage2


async def test_concurrent_reads_share_one_scan() -> None:
    calls = 0
    gate = asyncio.Event()

    async def _compute():
        nonlocal calls
        calls += 1
        await gate.wait()
        return [_entry("paper/1.21.1/1")], _usage()

    tasks = [asyncio.create_task(router._get_lec_snapshot("key-b", _compute)) for _ in range(5)]
    await asyncio.sleep(0.05)
    gate.set()
    results = await asyncio.gather(*tasks)
    assert calls == 1
    assert all(result == results[0] for result in results)


async def test_invalidate_forces_rescan() -> None:
    calls = 0

    async def _compute():
        nonlocal calls
        calls += 1
        return [_entry("paper/1.21.1/1")], _usage()

    await router._get_lec_snapshot("key-c", _compute)
    router.invalidate_lec_cache_snapshot()
    await router._get_lec_snapshot("key-c", _compute)
    assert calls == 2


async def test_changed_fingerprint_misses_snapshot() -> None:
    calls = 0

    async def _compute():
        nonlocal calls
        calls += 1
        return [_entry("paper/1.21.1/1")], _usage()

    await router._get_lec_snapshot("key-d", _compute)
    await router._get_lec_snapshot("key-d-changed", _compute)
    assert calls == 2


async def test_expired_snapshot_rescans() -> None:
    calls = 0

    async def _compute():
        nonlocal calls
        calls += 1
        return [_entry("paper/1.21.1/1")], _usage()

    await router._get_lec_snapshot("key-e", _compute)
    router._lec_snapshot_state["expires_at"] = time.monotonic() - 1
    await router._get_lec_snapshot("key-e", _compute)
    assert calls == 2
