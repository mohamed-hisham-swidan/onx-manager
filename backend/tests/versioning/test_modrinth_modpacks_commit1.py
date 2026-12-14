"""Regression tests for Commit 1: Modrinth modpack search & direct inspect (Option A)."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException, Request

from app.api.v1.routers import modpacks_upgrades
from app.api.v1.routers import plugins as plugins_router
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.modules.plugin.infrastructure.providers.base import (
    PluginFile,
    PluginSearchPage,
    PluginVersionInfo,
)
from app.modules.plugin.infrastructure.providers.modrinth import ModrinthProvider
from app.modules.versioning.domain.events import ModpackArchiveProgressEvent
from tests.versioning.test_upgrades import (
    _POSIX_ONLY,
    SIMPLE_SERVER_ID,
    _make_mrpack_bytes,
    _mrpack_entry,
)
from tests.versioning.test_upgrades import p55_api as upgrade_api_fixture

p55_api = upgrade_api_fixture

_SIMPLE = f"/api/v1/servers/{SIMPLE_SERVER_ID}"


@pytest.mark.asyncio
async def test_modrinth_provider_search_modpack_facets_and_parsing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[tuple[str, dict[str, str] | None]] = []

    async def fake_get_json(
        _self: ModrinthProvider, path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        captured.append((path, params))
        return {
            "total_hits": 5,
            "hits": [
                {
                    "project_id": "pack123",
                    "slug": "fabulously-optimized",
                    "title": "Fabulously Optimized",
                    "description": "Fast Fabric modpack",
                    "author": "robotkoer",
                    "project_type": "modpack",
                    "all_project_types": ["modpack"],
                    "downloads": 123456,
                    "follows": 4567,
                    "icon_url": "https://cdn.modrinth.com/icon.png",
                    "latest_version": "ver123",
                    "categories": ["fabric", "optimization"],
                    "client_side": "required",
                    "server_side": "optional",
                    "date_modified": "2026-01-01T00:00:00Z",
                },
                {
                    "project_id": "server123",
                    "title": "Dedicated Server Pack",
                    "project_type": "modpack",
                    "client_side": "unsupported",
                    "server_side": "required",
                },
                {
                    "project_id": "client123",
                    "title": "Sodium Plus",
                    "description": "A client-side optimization modpack with a few extra tweaks",
                    "project_type": "modpack",
                    "server_side": "unsupported",
                },
                {"project_id": "unspecified", "project_type": "modpack"},
                {"project_id": "unknown", "project_type": "modpack", "server_side": "unknown"},
            ],
        }

    ModrinthProvider.clear_cache()
    monkeypatch.setattr(ModrinthProvider, "_get_json", fake_get_json)

    provider = ModrinthProvider()
    page = await provider.search(
        "fabulously",
        project_type="modpack",
        loader="fabric",
        game_version="1.21.1",
        sort="downloads",
        limit=10,
        offset=0,
    )

    assert len(captured) == 1
    path, params = captured[0]
    assert path == "/search"
    assert params is not None
    assert params["query"] == "fabulously"
    assert params["index"] == "downloads"
    facets = json.loads(params["facets"])
    assert ["project_type:modpack"] in facets
    assert ["categories:fabric"] in facets
    assert ["server_side:required", "server_side:optional"] in facets
    assert ["versions:1.21.1"] in facets

    assert page.total_hits == 2
    assert [item.project_id for item in page.items] == ["pack123", "server123"]
    assert [item.server_side for item in page.items] == ["optional", "required"]
    item = page.items[0]
    assert "modpack" in item.project_types
    assert item.loaders == ["fabric"]


@pytest.mark.asyncio
async def test_modrinth_provider_search_modpack_default_modded_loaders(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, str] | None] = []

    async def fake_get_json(
        _self: ModrinthProvider, _path: str, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        captured.append(params)
        return {"total_hits": 0, "hits": []}

    ModrinthProvider.clear_cache()
    monkeypatch.setattr(ModrinthProvider, "_get_json", fake_get_json)

    provider = ModrinthProvider()
    await provider.search("", project_type="modpack")

    assert len(captured) == 1
    assert captured[0] is not None
    facets = json.loads(captured[0]["facets"])
    assert ["project_type:modpack"] in facets
    assert [
        "categories:fabric",
        "categories:forge",
        "categories:neoforge",
        "categories:quilt",
    ] in facets
    assert ["server_side:required", "server_side:optional"] in facets


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_server_marketplace_search_preserves_modpack_with_compatible_only(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded_calls: list[dict[str, Any]] = []

    class FakeProvider:
        async def search(self, query: str, **kwargs: Any) -> PluginSearchPage:
            recorded_calls.append({"query": query, **kwargs})
            return PluginSearchPage(items=[], total_hits=0, offset=0, limit=20)

    monkeypatch.setattr(
        plugins_router,
        "build_plugin_catalog_provider",
        lambda: FakeProvider(),
    )

    resp = await p55_api.client.get(
        f"{_SIMPLE}/plugins/marketplace/search",
        params={"project_type": "modpack", "compatible_only": "true", "query": "cobble"},
        headers=p55_api.headers,
    )
    assert resp.status_code == 200, resp.text
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["project_type"] == "modpack"
    assert recorded_calls[0]["loader"] == "fabric"
    assert recorded_calls[0]["game_version"] == "1.20.4"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_inspect_modpack_from_modrinth_version_id_and_validations(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive_bytes = _make_mrpack_bytes(
        mc_version="1.20.4",
        loader_key="fabric-loader",
        loader_version="0.15.11",
        files=[_mrpack_entry("mods/sodium.jar", b"sodium-mod-bytes")],
    )
    sha1 = hashlib.sha1(archive_bytes).hexdigest()
    sha512 = hashlib.sha512(archive_bytes).hexdigest()

    version_with_mrpack = PluginVersionInfo(
        version_id="ver-pack-1",
        project_id="proj-pack-1",
        name="Pack 1.0.0",
        version_number="1.0.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/data/proj-pack-1/versions/ver-pack-1/pack-1.0.0.mrpack",
                filename="pack-1.0.0.mrpack",
                size_bytes=len(archive_bytes),
                sha1=sha1,
                sha512=sha512,
                primary=True,
            )
        ],
    )
    version_without_mrpack = PluginVersionInfo(
        version_id="ver-jar-only",
        project_id="proj-mod-1",
        name="Mod 1.0.0",
        version_number="1.0.0",
        game_versions=["1.20.4"],
        loaders=["fabric"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/data/proj-mod-1/versions/ver-jar-only/mod.jar",
                filename="mod.jar",
                size_bytes=123,
                sha1="0" * 40,
                sha512="0" * 128,
                primary=True,
            )
        ],
    )

    async def fake_get_version(_self: ModrinthProvider, version_id: str) -> PluginVersionInfo:
        if version_id == "ver-pack-1":
            return version_with_mrpack
        return version_without_mrpack

    download_calls: list[dict[str, Any]] = []
    progress: list[ModpackArchiveProgressEvent] = []

    class ProgressListener(EventHandler):
        async def handle(self, event: DomainEvent) -> None:
            assert isinstance(event, ModpackArchiveProgressEvent)
            progress.append(event)

    p55_api.event_bus.subscribe("ModpackArchiveProgressEvent", ProgressListener())
    inspection_id = "12345678123456781234567812345678"

    async def fake_download(url: str, path: Path, **options: Any) -> None:
        download_calls.append({"url": url, **options})
        path.write_bytes(archive_bytes)
        await options["on_progress"](len(archive_bytes), len(archive_bytes))

    async def fake_get_projects(
        _self: ModrinthProvider, _ids: tuple[str, ...], **_kwargs: Any
    ) -> dict[str, object]:
        return {}

    monkeypatch.setattr(ModrinthProvider, "get_version", fake_get_version)
    monkeypatch.setattr(modpacks_upgrades, "download_modrinth_archive", fake_download)
    monkeypatch.setattr(ModrinthProvider, "get_projects_by_ids", fake_get_projects)

    # 1. Valid direct Modrinth inspect (multipart/form-data, matching browser FormData)
    ok_resp = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files=[
            ("modrinth_version_id", (None, "ver-pack-1")),
            ("modrinth_project_id", (None, "proj-pack-1")),
            ("inspection_id", (None, inspection_id)),
        ],
        headers=p55_api.headers,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    payload = ok_resp.json()
    assert payload["staged_pack_id"]
    assert payload["source"] == "modrinth"
    assert payload["mc_version"] == "1.20.4"
    assert payload["loader_id"] == "fabric"
    assert payload["loader_version"] == "0.15.11"
    assert len(payload["plan"]["files"]) == 1
    assert [(item.inspection_id, item.bytes_done, item.bytes_total) for item in progress] == [
        (inspection_id, 0, len(archive_bytes)),
        (inspection_id, len(archive_bytes), len(archive_bytes)),
    ]
    assert download_calls[0]["expected_sha512"] == sha512
    assert download_calls[0]["expected_size"] == len(archive_bytes)

    # 2. Missing both file and modrinth_version_id -> 422
    missing_resp = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files=[("format", (None, "auto"))],
        headers=p55_api.headers,
    )
    assert missing_resp.status_code == 422

    # 3. Supplying both file and modrinth_version_id -> 422
    both_resp = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files={"file": ("pack.mrpack", archive_bytes, "application/zip")},
        data={"modrinth_version_id": "ver-pack-1"},
        headers=p55_api.headers,
    )
    assert both_resp.status_code == 422

    # 4. Mismatched modrinth_project_id -> 422
    mismatch_resp = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files=[
            ("modrinth_version_id", (None, "ver-pack-1")),
            ("modrinth_project_id", (None, "wrong-project-id")),
        ],
        headers=p55_api.headers,
    )
    assert mismatch_resp.status_code == 422

    # 5. Version with no .mrpack file -> 422
    non_mrpack_resp = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files=[("modrinth_version_id", (None, "ver-jar-only"))],
        headers=p55_api.headers,
    )
    assert non_mrpack_resp.status_code == 422

    # A disconnected browser must not leave the CDN transfer or its partial archive running.
    started = asyncio.Event()
    cancelled = asyncio.Event()
    staged_paths: list[Path] = []

    async def held_download(_url: str, path: Path, **_options: Any) -> None:
        staged_paths.append(path)
        path.write_bytes(b"partial archive")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def receive_disconnect():
        await started.wait()
        return {"type": "http.disconnect"}

    monkeypatch.setattr(modpacks_upgrades, "download_modrinth_archive", held_download)
    async with asyncio.timeout(2):
        with pytest.raises(HTTPException, match="Modpack inspection cancelled") as failure:
            await modpacks_upgrades.inspect_modpack(
                SIMPLE_SERVER_ID,
                Request({"type": "http"}, receive_disconnect),
                p55_api.upgrade_service,
                {},
                EventBus(),
                modrinth_version_id="ver-pack-1",
            )
    assert failure.value.status_code == 499
    assert cancelled.is_set()
    assert not staged_paths[0].parent.exists()
