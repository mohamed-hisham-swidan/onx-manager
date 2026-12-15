from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import socket
import sys
import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import (
    CorruptedDownloadError,
    DownloadError,
    DownloadTimeoutError,
    UntrustedDownloadHostError,
)
from app.core.persistence.db import database
from app.modules.plugin.application.commands.install_modrinth_plugin import (
    InstallModrinthPluginCommand,
    InstallModrinthPluginHandler,
)
from app.modules.plugin.infrastructure.providers import (
    ModrinthProvider,
    build_plugin_catalog_provider,
    validate_plugin_providers,
)
from app.modules.plugin.infrastructure.providers import modrinth as modrinth_module
from app.modules.plugin.infrastructure.providers.base import (
    PluginFile,
    PluginVersionInfo,
    PluginVersionsPage,
)
from app.modules.plugin.infrastructure.providers.modrinth import (
    ModrinthProjectMeta,
    ModrinthVersionRecord,
)
from app.modules.plugin.infrastructure.repository import SQLPluginRepository
from app.modules.server.domain.aggregate import Server
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    ServerDeployment,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import MinecraftVersion, PluginId, ServerId
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.download_allowlist import (
    ALL_NORMATIVE_DOWNLOAD_HOSTS,
    DEFAULT_ALLOWED_DOWNLOAD_HOSTS,
    GITHUB_REDIRECT_ASSET_HOSTS,
    download_modrinth_archive,
    download_verified_bytes,
    download_verified_to_cas,
    normalize_allowed_host,
    validate_download_url,
)
from tests.helpers import build_test_app

CDN = "https://cdn.modrinth.com/data/abc/versions/1/file.jar"
_PUBLIC_IP = "93.184.216.34"


def _install_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin every host to one deterministic public IP for hermetic downloads."""

    def fake_getaddrinfo(host: object, port: object = 443, *args: object, **_kwargs: object):
        _ = host, args
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, int(port or 443)))]  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _pinned(url: str) -> str:
    return url.replace("cdn.modrinth.com", _PUBLIC_IP).replace(
        "github.com", _PUBLIC_IP
    ).replace("release-assets.githubusercontent.com", _PUBLIC_IP).replace(
        "objects.githubusercontent.com", _PUBLIC_IP
    )


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha512(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def _make_jar_bytes(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for fname, content in files.items():
            zf.writestr(fname, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


class _FakeContent:
    def __init__(self, body: bytes) -> None:
        self._body = body

    async def read(self, _size: int = -1) -> bytes:
        body, self._body = self._body, b""
        return body


class _FakeResponse:
    def __init__(self, status: int, *, body: bytes = b"", headers: dict | None = None) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _FakeContent(body)

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, object]]] = []

    def get(
        self,
        url: str,
        *,
        allow_redirects: bool = True,
        headers: dict[str, str] | None = None,
        server_hostname: str | None = None,
        timeout: object = None,
        **_kwargs: object,
    ) -> _FakeResponse:
        self.calls.append(
            (
                url,
                {
                    "allow_redirects": allow_redirects,
                    "headers": headers,
                    "server_hostname": server_hostname,
                    "timeout": timeout,
                },
            )
        )
        return self._responses.pop(0)


class _JsonResponse:
    def __init__(
        self,
        status: int,
        payload: object | None = None,
        headers: dict | None = None,
    ) -> None:
        self.status = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}

    async def __aenter__(self) -> _JsonResponse:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False

    async def json(self) -> object:
        return self._payload


class _JsonSession:
    def __init__(self, responses: list[_JsonResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, str]] = []

    def request(self, method: str, url: str, **_kwargs: object) -> _JsonResponse:
        self.calls.append((method, url))
        return self._responses.pop(0)


class TestCatalogProviderFactory:
    def test_validate_and_build_provider(self) -> None:
        assert validate_plugin_providers("modrinth") == ["modrinth"]
        assert validate_plugin_providers(" Modrinth ") == ["modrinth"]

        assert isinstance(build_plugin_catalog_provider(), ModrinthProvider)
        assert isinstance(build_plugin_catalog_provider(name="modrinth"), ModrinthProvider)
        assert isinstance(
            build_plugin_catalog_provider(settings=AppSettings(plugin_providers="modrinth")),
            ModrinthProvider,
        )

        for bad_value, match in (
            ("", "at least one provider"),
            ("modrinth,modrinth", "exactly one provider"),
            ("curseforge", "Unknown plugin catalog provider"),
            ("modrinth,curseforge", "curseforge"),
        ):
            with pytest.raises(ValueError, match=match):
                validate_plugin_providers(bad_value)
            with pytest.raises(ValueError, match=match):
                build_plugin_catalog_provider(settings=AppSettings(plugin_providers=bad_value))

        with pytest.raises(ValueError, match="Unknown plugin catalog provider"):
            build_plugin_catalog_provider(name="curseforge")


class TestModrinthProvider:
    async def test_search_facets_loaders_dual_types_and_injection_guard(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        captured_params: dict = {}

        async def mock_get_json(_path: str, params: dict | None = None) -> dict:
            nonlocal captured_params
            captured_params = params or {}
            return {
                "hits": [
                    {
                        "project_id": "proj-1",
                        "slug": "paper-plugin",
                        "title": "Paper Plugin",
                        "all_project_types": ["plugin"],
                        "categories": ["paper", "purpur", "economy"],
                        "client_side": "unsupported",
                        "server_side": "required",
                        "date_modified": "2025-01-01T00:00:00Z",
                        "color": 123456,
                    },
                    {
                        "project_id": "proj-2",
                        "slug": "fabric-mod",
                        "title": "Fabric Mod",
                        "all_project_types": ["mod"],
                    },
                    {
                        "project_id": "luckperms",
                        "slug": "luckperms",
                        "title": "LuckPerms",
                        "project_type": "mod",
                        "categories": ["paper", "spigot", "fabric", "forge"],
                        "downloads": 1000,
                        "follows": 100,
                    },
                ],
                "total_hits": 10,
            }

        monkeypatch.setattr(provider, "_get_json", mock_get_json)

        page = await provider.search("worldedit")
        assert [item.project_id for item in page.items] == ["proj-1", "luckperms"]
        assert page.total_hits == 10
        assert page.items[0].loaders == ["paper", "purpur"]
        assert page.items[0].client_side == "unsupported"
        assert set(page.items[1].project_types) == {"plugin", "mod"}
        assert "project_type:plugin" in captured_params["facets"]
        assert "categories:paper" in captured_params["facets"]

        mod_page = await provider.search("sodium", project_type="mod", loader="NeoForge")
        assert [item.project_id for item in mod_page.items] == ["proj-2", "luckperms"]
        assert '["categories:neoforge"]' in captured_params["facets"]
        mod_facets = json.loads(captured_params["facets"])
        assert ["server_side:required", "server_side:optional"] in mod_facets

        # Sort & game_version facets, and invalid loader/game_version ignored safely
        await provider.search(
            query="essentials",
            project_type="plugin",
            loader="paper",
            sort="downloads",
            game_version="1.21.1",
        )
        assert captured_params["index"] == "downloads"
        facets = json.loads(captured_params["facets"])
        assert ["categories:paper", "categories:spigot", "categories:bukkit"] in facets
        assert ["versions:1.21.1"] in facets

        await provider.search("shop", loader="paper", category="economy", server_side="required")
        facets = json.loads(captured_params["facets"])
        assert ["categories:economy"] in facets
        assert ["categories:paper", "categories:spigot", "categories:bukkit"] in facets
        assert ["server_side:required"] in facets
        assert ["server_side:required", "server_side:optional"] not in facets

        await provider.search("shop", category='economy"],["evil', server_side="unsupported")
        assert "evil" not in captured_params["facets"]
        assert "server_side:unsupported" not in captured_params["facets"]

        await provider.search(
            "worldedit", loader='"categories:paper"],["evil', game_version='1.21"]'
        )
        raw_facets = captured_params["facets"]
        assert "evil" not in raw_facets
        assert "categories:paper" in raw_facets
        parsed_facets = json.loads(raw_facets)
        assert not any(
            isinstance(group, list) and any(item.startswith("versions:") for item in group)
            for group in parsed_facets
        )

    async def test_search_missing_total_hits_defaults_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        monkeypatch.setattr(provider, "_get_json", AsyncMock(return_value={"hits": []}))
        page = await provider.search("worldedit")
        assert page.items == []
        assert page.total_hits == 0

    async def test_get_project_resolves_team_author_and_followers(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        payloads = {
            "/project/proj-2": {
                "id": "proj-2",
                "slug": "team-project",
                "wiki_url": "https://example.org/wiki",
                "source_url": "http://example.org/source",
                "title": "Team Project",
                "team": "team-abc",
                "followers": 7100,
                "follows": 0,
                "client_side": "optional",
                "server_side": "required",
            },
            "/team/team-abc/members": [
                {"role": "Member", "user": {"username": "Contributor"}},
                {"role": "Owner", "user": {"username": "OwnerName"}},
            ],
        }

        async def mock_get_json(path: str, _params: dict | None = None) -> dict | list:
            return payloads[path]

        monkeypatch.setattr(provider, "_get_json", mock_get_json)
        project = await provider.get_project("proj-2")
        assert project.author == "OwnerName"
        assert project.follows == 7100
        assert project.wiki_url == "https://example.org/wiki"
        assert project.source_url == "http://example.org/source"
        assert project.client_side == "optional"

        async def failing_team_get_json(path: str, _params: dict | None = None) -> dict:
            if path.startswith("/project/"):
                return {
                    "id": "proj-3",
                    "team": "team-xyz",
                    "wiki_url": "JavaScript:alert(1)",
                    "source_url": "data:text/html,unsafe",
                }
            raise DownloadError(path, 500)

        monkeypatch.setattr(provider, "_get_json", failing_team_get_json)
        fallback = await provider.get_project("proj-3")
        assert fallback.author == ""
        assert fallback.wiki_url is None
        assert fallback.source_url is None

    def test_safe_http_url_rejects_unsafe_and_malformed_urls(self) -> None:
        from app.modules.plugin.infrastructure.providers.modrinth import _safe_http_url

        assert _safe_http_url("https://example.org/wiki") == "https://example.org/wiki"
        assert _safe_http_url("http://example.org:8080/source?a=1#b") == "http://example.org:8080/source?a=1#b"
        assert _safe_http_url("https://[::1]/wiki") == "https://[::1]/wiki"
        assert _safe_http_url(" https://example.org/wiki ") == "https://example.org/wiki"

        for bad in (
            None,
            123,
            "",
            "javascript:alert(1)",
            "JavaScript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "//evil.example/wiki",
            "http://",
            "http:///path",
            "https://[",
            "https://example.org:abc/wiki",
            "https://example.org:99999/wiki",
            "https://evil host/wiki",
            "https://example.org/wiki\r\nX-Injected: 1",
            "https:example.org/wiki",
        ):
            assert _safe_http_url(bad) is None, f"Expected None for {bad!r}"

    async def test_get_project_versions_slicing_and_changelog_deps(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()

        async def mock_versions(_path: str, _params: dict | None = None) -> list[dict]:
            return [
                {
                    "id": f"v{i}",
                    "project_id": "proj-1",
                    "name": f"v{i}",
                    "version_number": f"{i}.0.0",
                    "changelog": "## Fixed\n- Memory leak" if i == 0 else "",
                    "dependencies": (
                        [
                            {"project_id": "dep-req-1", "dependency_type": "required"},
                            {"project_id": "dep-req-1", "dependency_type": "required"},
                            {"project_id": "dep-opt-1", "dependency_type": "optional"},
                            {"version_id": "ver-only", "dependency_type": "required"},
                            {"project_id": "dep-req-2", "dependency_type": "required"},
                        ]
                        if i == 0
                        else []
                    ),
                }
                for i in range(25)
            ]

        monkeypatch.setattr(provider, "_get_json", mock_versions)
        all_page = await provider.get_project_versions("proj-1")
        assert all_page.total == 25
        assert all_page.items[0].changelog == "## Fixed\n- Memory leak"
        assert all_page.items[0].required_dependencies == ["dep-req-1", "dep-req-2"]

        sliced = await provider.get_project_versions("proj-1", limit=10, offset=10)
        assert len(sliced.items) == 10
        assert sliced.items[0].version_id == "v10"
        assert sliced.items[-1].version_id == "v19"

    async def test_ttl_cache_and_429_and_404_behavior(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ModrinthProvider.clear_cache()
        provider = ModrinthProvider()
        calls = 0

        class _Client:
            def __init__(self, statuses: list[int]) -> None:
                self._statuses = statuses

            def get(self, _url: str, **_kwargs: object):
                nonlocal calls
                calls += 1
                status = self._statuses.pop(0)

                class _Resp:
                    def __init__(self, st: int) -> None:
                        self.status = st
                        self.headers = {"Retry-After": "2"} if st == 429 else {}

                    async def json(self) -> dict:
                        return {"hits": [], "total_hits": 0, "id": "p1"}

                    async def text(self) -> str:
                        return "rate limited" if self.status == 429 else ""

                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *_args: object) -> bool:
                        return False

                return _Resp(status)

        monkeypatch.setattr(modrinth_module, "get_http_client", lambda: _Client([200, 200]))
        await provider.search(query="worldedit")
        await provider.search(query="worldedit")
        assert calls == 1

        ModrinthProvider.clear_cache()
        await provider.search(query="worldedit")
        assert calls == 2
        ModrinthProvider.clear_cache()

        sleeps: list[float] = []

        async def fake_sleep(delay: float) -> None:
            sleeps.append(delay)

        monkeypatch.setattr(modrinth_module, "get_http_client", lambda: _Client([429, 200]))
        monkeypatch.setattr(modrinth_module.asyncio, "sleep", fake_sleep)
        data = await provider._get_json("/project/p1")
        assert data["id"] == "p1"
        assert sleeps and sleeps[0] >= 2.0

        attempts = 0

        async def mock_do_get_json(_self, _client, url: str, _params: object) -> dict:
            nonlocal attempts
            attempts += 1
            raise DownloadError(url, 404)

        monkeypatch.setattr(ModrinthProvider, "_do_get_json", mock_do_get_json)
        with pytest.raises(DownloadError) as exc_info:
            await provider._get_json("/project/nonexistent")
        assert exc_info.value.status == 404
        assert attempts == 1
        ModrinthProvider.clear_cache()

    async def test_download_host_validation_parallel_ranges_and_no_404_retry(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        for bad_url in ("https://evil.com/malicious.jar", "http://cdn.modrinth.com/file.jar"):
            with pytest.raises(DownloadError, match="not a valid Modrinth domain"):
                await provider.download(bad_url)

        payload = b"A" * 400_000 + b"B" * 400_000 + b"C" * 160_000
        captured_calls: list[tuple[str | None, aiohttp.ClientTimeout]] = []

        class _ChunkContent:
            def __init__(self, data: bytes) -> None:
                self._chunks = [data[i : i + 65536] for i in range(0, len(data), 65536)] + [b""]

            async def read(self, _n: int) -> bytes:
                return self._chunks.pop(0)

        class _RangeResp:
            def __init__(self, data: bytes, headers: dict[str, str]) -> None:
                self.status = 206
                self.content = _ChunkContent(data)
                self.headers = headers

            async def __aenter__(self) -> _RangeResp:
                return self

            async def __aexit__(self, *_args: object) -> bool:
                return False

        from unittest.mock import MagicMock

        def fake_range_get(_url: str, **kwargs: object) -> _RangeResp:
            headers = kwargs.get("headers") or {}
            range_hdr = headers["Range"]  # type: ignore[index]
            captured_calls.append((range_hdr, kwargs["timeout"]))  # type: ignore[arg-type]
            start_s, end_s = range_hdr.removeprefix("bytes=").split("-")
            start, end = int(start_s), min(len(payload) - 1, int(end_s))
            return _RangeResp(
                payload[start : end + 1],
                {"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            )

        range_session = MagicMock(spec=aiohttp.ClientSession)
        range_session.get.side_effect = fake_range_get
        monkeypatch.setattr(modrinth_module, "get_http_client", lambda: range_session)
        result = await provider.download("https://cdn.modrinth.com/data/abc/VeinMiner.jar")
        assert result == payload
        assert len(captured_calls) > 1
        for _hdr, timeout in captured_calls:
            assert timeout.total is None
            assert timeout.connect == timeout.sock_connect == 15
            assert timeout.sock_read == modrinth_module.MODRINTH_DOWNLOAD_READ_TIMEOUT_SECONDS

        dl_calls = 0

        async def _fake_do_download(_client, url: str) -> bytes:
            nonlocal dl_calls
            dl_calls += 1
            raise DownloadError(url, 404)

        monkeypatch.setattr(modrinth_module, "get_http_client", lambda: object())
        monkeypatch.setattr(provider, "_do_download", _fake_do_download)
        with pytest.raises(DownloadError) as exc_info:
            await provider.download("https://cdn.modrinth.com/data/missing.jar")
        assert exc_info.value.status == 404
        assert dl_calls == 1

    async def test_modrinth_archive_has_a_total_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def stalled_download(_client: object, _url: str) -> bytes:
            await asyncio.Event().wait()
            raise AssertionError("archive download was not cancelled")

        provider = ModrinthProvider()
        monkeypatch.setattr(modrinth_module, "_DOWNLOAD_TOTAL_TIMEOUT_SECONDS", 0.01)
        monkeypatch.setattr(modrinth_module, "get_http_client", object)
        monkeypatch.setattr(provider, "_do_download", stalled_download)

        async with asyncio.timeout(1):
            with pytest.raises(DownloadTimeoutError, match="Download timed out"):
                await provider.download(CDN)

    async def test_marketplace_router_returns_404(self) -> None:
        from tests.helpers import seed_principal_api_key

        app, _, _, _ = build_test_app()
        headers = await seed_principal_api_key(
            "test-modrinth-owner",
            role="owner",
            permissions=["admin:full", "plugin:manage", "global:*"],
        )

        async def mock_get_project(_self, project_id: str) -> object:
            raise DownloadError(f"https://api.modrinth.com/v2/project/{project_id}", 404)

        with patch.object(ModrinthProvider, "get_project", mock_get_project):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
                resp = await ac.get(
                    "/api/v1/marketplace/projects/missing-plugin",
                    headers=headers,
                )
        assert resp.status_code == 404


class TestModrinthBatchAndRateLimit:
    @staticmethod
    def _hash(index: int, length: int = 128) -> str:
        return f"{index:0{length}x}"

    async def test_batch_hash_and_id_chunking_never_searches(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        calls: list[tuple[str, str, dict, dict]] = []

        async def fake_request(
            method: str,
            path: str,
            *,
            json_body: dict | None = None,
            params: dict | None = None,
            **_kwargs: object,
        ) -> dict | list:
            calls.append((method, path, json_body or {}, params or {}))
            return {} if method == "POST" else []

        monkeypatch.setattr(provider, "_request_json_with_ratelimit", fake_request)
        hashes = [self._hash(i) for i in range(450)]
        ids = [f"v{i}" for i in range(450)]

        await provider.lookup_version_files_by_hashes(hashes)
        await provider.lookup_version_updates_by_hashes(
            hashes, loaders=["fabric"], game_versions=["1.21.4"]
        )
        await provider.get_versions_by_ids(ids)
        await provider.get_projects_by_ids(ids)

        assert [len(c[2]["hashes"]) for c in calls if c[1] == "/version_files"] == [200, 200, 50]
        upd_calls = [c for c in calls if c[1] == "/version_files/update"]
        assert [len(c[2]["hashes"]) for c in upd_calls] == [200, 200, 50]
        assert upd_calls[0][2]["loaders"] == ["fabric"]
        assert upd_calls[0][2]["game_versions"] == ["1.21.4"]
        assert [len(json.loads(c[3]["ids"])) for c in calls if c[1] == "/versions"] == [
            200,
            200,
            50,
        ]
        assert [len(json.loads(c[3]["ids"])) for c in calls if c[1] == "/projects"] == [
            200,
            200,
            50,
        ]
        assert all(c[1] != "/search" for c in calls)

    async def test_client_only_environment_and_project_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        d1, d2, d3 = self._hash(1), self._hash(2), self._hash(3)

        async def fake_request(
            _method: str, _path: str, *, json_body: dict | None = None, **_kwargs: object
        ) -> dict:
            req_hashes = (json_body or {}).get("hashes", [])
            if d1 in req_hashes:
                return {
                    d1: {
                        "id": "ver-1",
                        "project_id": "proj-1",
                        "name": "Version",
                        "version_number": "1.0",
                        "version_type": "release",
                        "game_versions": ["1.20.1"],
                        "loaders": ["fabric"],
                        "environment": "client_only",
                        "server_side": "required",
                        "files": [],
                        "dependencies": [],
                    }
                }
            return {
                d2: {
                    "id": "ver-2",
                    "project_id": "proj-2",
                    "name": "Version",
                    "version_number": "1.0",
                    "version_type": "release",
                    "game_versions": ["1.20.1"],
                    "loaders": ["fabric"],
                    "server_side": "unsupported",
                    "files": [],
                    "dependencies": [],
                }
            }

        monkeypatch.setattr(provider, "_request_json_with_ratelimit", fake_request)
        assert (await provider.lookup_version_files_by_hashes([d1]))[
            d1
        ].environment == "client_only"
        assert (await provider.lookup_version_files_by_hashes([d2]))[d2].environment is None

        async def fake_lookup(_hashes: object, *, algorithm: str = "sha512") -> dict:
            del algorithm
            return {
                d3: ModrinthVersionRecord(
                    version_id="ver-3",
                    project_id="proj-3",
                    name="Version",
                    version_number="1.0",
                    version_type="release",
                    game_versions=("1.20.1",),
                    loaders=("fabric",),
                    environment=None,
                    files=(),
                    dependencies=(),
                )
            }

        async def fake_projects(_ids: object) -> dict:
            return {
                "proj-3": ModrinthProjectMeta(
                    project_id="proj-3",
                    slug="proj",
                    title="Project",
                    project_type="mod",
                    client_side="required",
                    server_side="unsupported",
                    loaders=("fabric",),
                    game_versions=("1.20.1",),
                )
            }

        monkeypatch.setattr(provider, "lookup_version_files_by_hashes", fake_lookup)
        monkeypatch.setattr(provider, "get_projects_by_ids", fake_projects)
        client_only, matched, projects = await provider.classify_client_only_jars_by_sha512([d3])
        assert client_only == {d3}
        assert d3 in matched
        assert projects["proj-3"].server_side == "unsupported"

    async def test_rate_limit_retries_backoff_exhaustion_400_and_remaining_zero(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = ModrinthProvider()
        sleeps: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        monkeypatch.setattr(modrinth_module.asyncio, "sleep", fake_sleep)

        session_retry = _JsonSession(
            [
                _JsonResponse(429, headers={"Retry-After": "0"}),
                _JsonResponse(429, headers={"Retry-After": "0"}),
                _JsonResponse(200, payload={"ok": True}),
            ]
        )
        monkeypatch.setattr(modrinth_module, "get_http_client", lambda: session_retry)
        assert await provider._request_json_with_ratelimit("GET", "/versions") == {"ok": True}
        assert sleeps == [1.0, 2.0]

        sleeps.clear()
        monkeypatch.setattr(
            modrinth_module,
            "get_http_client",
            lambda: _JsonSession([_JsonResponse(429, headers={"Retry-After": "0"})] * 4),
        )
        with pytest.raises(DownloadError) as exc:
            await provider._request_json_with_ratelimit("GET", "/versions", max_retries=3)
        assert exc.value.status == 429

        sleeps.clear()
        monkeypatch.setattr(
            modrinth_module, "get_http_client", lambda: _JsonSession([_JsonResponse(400)])
        )
        with pytest.raises(DownloadError) as exc_400:
            await provider._request_json_with_ratelimit("GET", "/projects")
        assert exc_400.value.status == 400
        assert sleeps == []

        sleeps.clear()
        monkeypatch.setattr(
            modrinth_module,
            "get_http_client",
            lambda: _JsonSession(
                [
                    _JsonResponse(
                        200,
                        payload={},
                        headers={"X-Ratelimit-Remaining": "0", "X-Ratelimit-Reset": "30"},
                    ),
                    _JsonResponse(200, payload={}),
                ]
            ),
        )
        await provider._request_json_with_ratelimit("GET", "/versions")
        await provider._request_json_with_ratelimit("GET", "/versions")
        assert sleeps and sleeps[0] > 0

    async def test_batch_projects_5xx_falls_back_to_singular_and_api_error_is_readable(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from app.modules.plugin.infrastructure.providers.base import (
            PluginFile,
            PluginVersionInfo,
            PluginVersionsPage,
        )
        from app.modules.versioning.domain.lockfile import (
            LoaderRef,
            LockfileFile,
            LockfileV21,
            Origin,
        )
        from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
        from app.modules.versioning.infrastructure.upgrade_matrix import (
            MatrixStatus,
            build_compatibility_matrix,
        )

        # 1. Human-readable DownloadError for Modrinth API metadata URLs vs CDN files
        api_err = DownloadError("https://api.modrinth.com/v2/version_files", 500)
        assert "Modrinth API is temporarily unavailable (HTTP 500)" in api_err.message
        assert "version_files" not in api_err.message
        cdn_err = DownloadError("https://cdn.modrinth.com/data/abc/versions/1/plugin.jar", 500)
        assert "Could not finish downloading plugin.jar" in cdn_err.message

        # 2. get_projects_by_ids falls back to singular /project/{id} when batch /projects 500s
        ModrinthProvider.clear_cache()
        provider = ModrinthProvider()
        async def fake_sleep(_s: float) -> None:
            return None

        monkeypatch.setattr(modrinth_module.asyncio, "sleep", fake_sleep)
        monkeypatch.setattr(
            modrinth_module,
            "get_http_client",
            lambda: _JsonSession([_JsonResponse(500), _JsonResponse(500)]),
        )
        singular_calls: list[str] = []

        async def fake_get_json(path: str, _params: dict | None = None) -> dict:
            singular_calls.append(path)
            return {
                "id": "proj1",
                "slug": "chunky",
                "title": "Chunky",
                "project_type": "plugin",
                "server_side": "required",
                "client_side": "unsupported",
            }

        monkeypatch.setattr(provider, "_get_json", fake_get_json)
        try:
            metas = await provider.get_projects_by_ids(["proj1"], max_retries=1)
        finally:
            ModrinthProvider.clear_cache()
        assert singular_calls == ["/project/proj1"]
        assert "proj1" in metas and metas["proj1"].server_side == "required"

        # 3. build_compatibility_matrix degrades gracefully when /version_files returns 500
        sha_known = "a" * 128
        sha_custom = "b" * 128
        lockfile = LockfileV21(
            format=2,
            mc="1.21.11",
            loader=LoaderRef(id="purpur", version="2568"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="plugins/Chunky.jar",
                    sha256="1" * 64,
                    sha512=sha_known,
                    size=1024,
                    optional=False,
                    env_server="required",
                    origin=Origin.MODRINTH,
                    project_id="proj1",
                    version_id="ver-old",
                ),
                LockfileFile(
                    path="plugins/Custom.jar",
                    sha256="2" * 64,
                    sha512=sha_custom,
                    size=512,
                    optional=False,
                    env_server="required",
                    origin=Origin.USER,
                ),
            ),
        )

        class _DegradedModrinth:
            async def lookup_version_files_by_hashes(self, *_args, **_kwargs):
                raise DownloadError("https://api.modrinth.com/v2/version_files", 500)

            async def lookup_version_updates_by_hashes(self, *_args, **_kwargs):
                raise AssertionError("Should skip batch update call after /version_files 500")

            async def get_project_versions(self, project_id: str):
                assert project_id == "proj1"
                return PluginVersionsPage(
                    items=[
                        PluginVersionInfo(
                            version_id="ver-1211",
                            project_id="proj1",
                            name="Chunky 1.4.16",
                            version_number="1.4.16",
                            version_type="release",
                            game_versions=["1.21.1"],
                            loaders=["paper", "purpur"],
                            files=[
                                PluginFile(
                                    filename="Chunky-1.4.16.jar",
                                    url="https://cdn.modrinth.com/data/proj1/versions/ver-1211/Chunky-1.4.16.jar",
                                    primary=True,
                                    size_bytes=2048,
                                    sha512="c" * 128,
                                )
                            ],
                            date_published="2025-01-01T00:00:00Z",
                        )
                    ],
                    total=1,
                )

            async def get_projects_by_ids(self, _project_ids):
                return metas

        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="purpur", version="latest"),
            modrinth_client=_DegradedModrinth(),  # type: ignore[arg-type]
            cas=ArtifactCas(tmp_path / "cas"),
        )
        by_path = {e.path: e for e in matrix.entries}
        assert by_path["plugins/Chunky.jar"].status == MatrixStatus.CARRIED
        assert by_path["plugins/Chunky.jar"].target_version_id == "ver-1211"
        assert by_path["plugins/Custom.jar"].status == MatrixStatus.WARNING_UNRESOLVED_CARRIED
        assert "temporarily unavailable" in by_path["plugins/Custom.jar"].detail


class TestDownloadAllowList:
    def test_normative_hosts_and_github_release_rules(self) -> None:
        assert len(ALL_NORMATIVE_DOWNLOAD_HOSTS) == 20
        assert len(DEFAULT_ALLOWED_DOWNLOAD_HOSTS) == 16
        assert "api.purpurmc.org" in DEFAULT_ALLOWED_DOWNLOAD_HOSTS

        for host in sorted(DEFAULT_ALLOWED_DOWNLOAD_HOSTS):
            validated = validate_download_url(f"https://{host}/path/file.bin")
            assert validated.host == host
            assert validated.is_github_release_origin is False

        gh = validate_download_url("https://github.com/owner/repo/releases/download/v1.0/thing.jar")
        assert gh.host == "github.com"
        assert gh.is_github_release_origin is True

    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/owner/repo/raw/main/thing.jar",
            "https://github.com/owner/repo/archive/refs/heads/main.zip",
            "https://github.com/owner/repo/releases/download/../etc/passwd",
            "https://github.com/owner/repo/releases/download/%2e%2e/thing.jar",
            "http://cdn.modrinth.com/file.jar",
            "https://user:pass@cdn.modrinth.com/file.jar",
            "https://cdn.modrinth.com:8443/file.jar",
            "https://127.0.0.1/file.jar",
            "https://[::1]/file.jar",
            "https://2130706433/file.jar",
            "https://0x7f000001/file.jar",
            "https://unlisted.example.com/file.jar",
        ],
    )
    def test_invalid_and_ssrf_urls_rejected(self, url: str) -> None:
        with pytest.raises(UntrustedDownloadHostError):
            validate_download_url(url)

    @pytest.mark.parametrize("host", sorted(GITHUB_REDIRECT_ASSET_HOSTS))
    def test_github_asset_hosts_require_release_redirect(self, host: str) -> None:
        with pytest.raises(UntrustedDownloadHostError) as exc:
            validate_download_url(f"https://{host}/owner/repo/asset")
        assert exc.value.reason == "github_asset_host_requires_release_redirect"

        validated = validate_download_url(
            f"https://{host}/owner/repo/asset", from_github_release=True
        )
        assert validated.host == host

    def test_extra_allowed_hosts_and_normalization(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_public_dns(monkeypatch)
        assert normalize_allowed_host("CDN.Modrinth.COM.") == "cdn.modrinth.com"
        with pytest.raises(UntrustedDownloadHostError):
            normalize_allowed_host("*.modrinth.com")

        validated = validate_download_url(
            "https://mirror.example.com/file.jar",
            extra_allowed_hosts=["mirror.example.com"],
        )
        assert validated.host == "mirror.example.com"
        with pytest.raises(UntrustedDownloadHostError):
            validate_download_url(
                "https://mirror.example.com/file.jar",
                extra_allowed_hosts=["1.2.3.4"],
            )
        with pytest.raises(UntrustedDownloadHostError):
            validate_download_url(
                "http://mirror.example.com/file.jar",
                extra_allowed_hosts=["mirror.example.com"],
            )

    @pytest.mark.skipif(
        os.name != "posix",
        reason="ArtifactCas requires a POSIX environment; Windows = Simple-only",
    )
    async def test_verified_download_to_cas_redirects_and_integrity_checks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_public_dns(monkeypatch)
        cas = ArtifactCas(tmp_path / "cas")
        body = b"verified-content"
        session = _FakeSession([_FakeResponse(200, body=body)])
        res = await download_verified_to_cas(
            CDN,
            cas,
            expected_size=len(body),
            expected_sha512=_sha512(body),
            expected_sha1=_sha1(body),
            expected_sha256=_sha256(body),
            client=session,
        )
        assert res.size == len(body) and cas.has(_sha256(body))
        assert session.calls[0][0] == _pinned(CDN)
        assert session.calls[0][1]["headers"] == {"Host": "cdn.modrinth.com"}
        assert session.calls[0][1]["server_hostname"] == "cdn.modrinth.com"
        assert session.calls[0][1]["allow_redirects"] is False

        # Validated GitHub release redirect
        gh_body = b"github-asset"
        gh_session = _FakeSession(
            [
                _FakeResponse(
                    302, headers={"Location": "https://release-assets.githubusercontent.com/asset"}
                ),
                _FakeResponse(200, body=gh_body),
            ]
        )
        gh_res = await download_verified_to_cas(
            "https://github.com/owner/repo/releases/download/v1/thing.jar", cas, client=gh_session
        )
        assert gh_res.redirect_count == 1 and cas.has(gh_res.sha256)

        # Unlisted redirect & too many redirects
        with pytest.raises(UntrustedDownloadHostError):
            await download_verified_to_cas(
                CDN,
                cas,
                client=_FakeSession(
                    [_FakeResponse(302, headers={"Location": "https://evil.example.com/file"})]
                ),
            )
        with pytest.raises(DownloadError, match="Could not finish downloading") as redirected:
            await download_verified_to_cas(
                CDN,
                cas,
                client=_FakeSession(
                    [
                        _FakeResponse(302, headers={"Location": f"https://cdn.modrinth.com/hop{i}"})
                        for i in range(6)
                    ]
                ),
            )
        assert redirected.value.status == 302
        assert redirected.value.details["detail"] == "Too many redirects"

        # Hash mismatch, size mismatch, oversized stream must not pollute CAS
        bad_body = b"corrupted-stream"
        with pytest.raises(CorruptedDownloadError):
            await download_verified_to_cas(
                CDN,
                cas,
                expected_sha512="0" * 128,
                client=_FakeSession([_FakeResponse(200, body=bad_body)]),
            )
        with pytest.raises(CorruptedDownloadError):
            await download_verified_to_cas(
                CDN,
                cas,
                expected_size=len(bad_body) + 10,
                client=_FakeSession([_FakeResponse(200, body=bad_body)]),
            )
        with pytest.raises(CorruptedDownloadError):
            await download_verified_to_cas(
                CDN,
                cas,
                expected_size=4,
                client=_FakeSession([_FakeResponse(200, body=bad_body)]),
            )
        assert not cas.has(_sha256(bad_body))

        # Transient 503 retry succeeds
        async def _no_sleep(_sec: float) -> None:
            return None

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.download_allowlist.asyncio.sleep", _no_sleep
        )
        retry_body = b"retry-success"
        retry_session = _FakeSession([_FakeResponse(503), _FakeResponse(200, body=retry_body)])
        retry_res = await download_verified_to_cas(
            CDN, cas, expected_sha256=_sha256(retry_body), max_retries=3, client=retry_session
        )
        assert cas.has(retry_res.sha256) and len(retry_session.calls) == 2

    @pytest.mark.skipif(sys.platform == "win32", reason="ArtifactCas requires POSIX")
    async def test_stalled_stream_retries_across_mirrors_and_surfaces_exhaustion(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_public_dns(monkeypatch)
        secondary = f"{CDN}?mirror=secondary"
        final = f"{CDN}?mirror=final"
        body = b"complete verified file"
        delays: list[float] = []

        class StalledContent(_FakeContent):
            async def read(self, size: int = -1) -> bytes:
                chunk = await super().read(size)
                if chunk:
                    return chunk
                await asyncio.Event().wait()
                raise AssertionError("stalled read was not cancelled")

        class ResetContent(_FakeContent):
            async def read(self, _size: int = -1) -> bytes:
                raise ConnectionResetError("connection reset")

        def stalled_response() -> _FakeResponse:
            response = _FakeResponse(200)
            response.content = StalledContent(b"partial file")
            return response

        async def record_backoff(delay: float) -> None:
            delays.append(delay)

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.download_allowlist._READ_TIMEOUT", 0.01
        )
        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.download_allowlist.asyncio.sleep",
            record_backoff,
        )
        cas = ArtifactCas(tmp_path / "cas")
        reset = _FakeResponse(200)
        reset.content = ResetContent(b"")
        session = _FakeSession([
            stalled_response(), _FakeResponse(429), reset,
            stalled_response(), _FakeResponse(200, body=body),
        ])
        async with asyncio.timeout(1):
            result = await download_verified_to_cas(
                CDN, cas, fallback_urls=[secondary, final],
                expected_sha256=_sha256(body), expected_size=len(body), client=session,
            )
        assert result.final_url == secondary
        assert cas.has(_sha256(body))
        assert [url for url, _ in session.calls] == [
            _pinned(u) for u in (CDN, secondary, final, CDN, secondary)
        ]
        assert delays == [0.5]

        delays.clear()
        exhausted = _FakeSession(
            [response for _ in range(3) for response in (_FakeResponse(503), stalled_response())]
        )
        async with asyncio.timeout(1):
            with pytest.raises(DownloadError, match="connection timed out or stalled"):
                await download_verified_to_cas(
                    CDN, cas, fallback_urls=[secondary], client=exhausted,
                )
        assert [url for url, _ in exhausted.calls] == [_pinned(u) for u in [CDN, secondary] * 3]
        assert delays == [0.5, 1.0]
        assert not list((cas.root / ".tmp").glob("*.part"))

    @pytest.mark.skipif(sys.platform == "win32", reason="ArtifactCas requires POSIX")
    async def test_continuously_readable_stream_still_has_a_file_deadline(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_public_dns(monkeypatch)

        class TrickleContent(_FakeContent):
            async def read(self, _size: int = -1) -> bytes:
                await asyncio.sleep(0.001)
                return b"x"

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.download_allowlist.MAX_FILE_DOWNLOAD_TIMEOUT",
            0.03,
        )
        cas = ArtifactCas(tmp_path / "cas")
        response = _FakeResponse(200)
        response.content = TrickleContent(b"")
        session = _FakeSession([response])
        async with asyncio.timeout(1):
            with pytest.raises(DownloadError, match="connection timed out or stalled"):
                await download_verified_to_cas(CDN, cas, client=session)
        assert len(session.calls) == 1
        assert not list((cas.root / ".tmp").glob("*.part"))

    @pytest.mark.parametrize(
        ("expected_size", "content_length", "seconds"),
        [(1, None, 300), (50 << 20, None, 1280), (None, (50 << 20) + 1, 1281),
         (None, 150 << 20, 1800), (None, None, 1800)],
    )
    @pytest.mark.skipif(sys.platform == "win32", reason="ArtifactCas requires POSIX")
    async def test_file_deadline_uses_manifest_or_response_size(
        self,
        tmp_path: Path,
        expected_size: int | None,
        content_length: int | None,
        seconds: int,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_public_dns(monkeypatch)
        deadlines: list[asyncio.Timeout] = []
        observed: list[float] = []
        real_timeout_at = asyncio.timeout_at
        loop = asyncio.get_running_loop()

        def capture_deadline(when: float) -> asyncio.Timeout:
            deadline = real_timeout_at(when)
            deadlines.append(deadline)
            return deadline

        class DisconnectedContent(_FakeContent):
            async def read(self, _size: int = -1) -> bytes:
                observed.append((deadlines[0].when() or 0) - loop.time())
                raise ConnectionResetError

        response = _FakeResponse(200)
        response.content = DisconnectedContent(b"")
        if content_length is not None:
            response.headers["Content-Length"] = str(content_length)
        cas = ArtifactCas(tmp_path / "cas")
        with (
            patch.object(asyncio, "timeout_at", side_effect=capture_deadline),
            pytest.raises(DownloadError),
        ):
            await download_verified_to_cas(
                CDN, cas, client=_FakeSession([response]),
                expected_size=expected_size, max_retries=1,
            )
        assert observed == pytest.approx([seconds], abs=0.5)

    @pytest.mark.parametrize("expires", [None, "stall", "total"])
    async def test_modpack_archive_total_deadline_does_not_relax_stall_protection(
        self, tmp_path: Path, expires: str | None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_public_dns(monkeypatch)

        class Chunks(_FakeContent):
            async def read(self, _size: int = -1) -> bytes:
                await asyncio.sleep(0)
                return next(chunks)

        chunks = iter((b"pack", b"-bytes", b""))
        body = b"pack-bytes"
        response = _FakeResponse(200)
        response.content = Chunks(b"")
        destination = tmp_path / "archive.mrpack"
        if expires == "stall":
            monkeypatch.setattr(
                "app.modules.versioning.infrastructure.download_allowlist._READ_TIMEOUT", 0,
            )
        elif expires == "total":
            monkeypatch.setattr(
                "app.modules.versioning.infrastructure.download_allowlist._download_budget",
                lambda _size: 0,
            )

        async with aiohttp.ClientSession() as client:
            with patch.object(client, "get", return_value=response) as get:
                args = {
                    "expected_size": len(body),
                    "expected_sha1": _sha1(body),
                    "expected_sha512": hashlib.sha512(body).hexdigest(),
                    "max_bytes": len(body),
                    "client": client,
                }
                if expires is None:
                    await download_modrinth_archive(CDN, destination, **args)
                    assert destination.read_bytes() == body
                else:
                    with pytest.raises(DownloadError, match="connection timed out or stalled"):
                        await download_modrinth_archive(CDN, destination, **args)

            if get.call_args is not None:
                assert get.call_args.args[0] == _pinned(CDN)
                assert get.call_args.kwargs["headers"] == {"Host": "cdn.modrinth.com"}
                assert get.call_args.kwargs["server_hostname"] == "cdn.modrinth.com"
                timeout = get.call_args.kwargs["timeout"]
                assert timeout.connect == timeout.sock_connect == 15
                assert timeout.sock_read == 30 and timeout.total is None
            else:
                # The zero total budget expires during DNS resolution, before
                # any transport call is made.
                assert expires == "total"

    async def test_download_verified_bytes_variant(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _install_public_dns(monkeypatch)
        body = b"bytes"
        data, result = await download_verified_bytes(
            CDN, expected_sha256=_sha256(body), client=_FakeSession([_FakeResponse(200, body=body)])
        )
        assert data == body and result.sha1 == _sha1(body)


def _version(
    version_number: str = "2.21.0",
    filename: str = "EssentialsX.jar",
    loaders: list[str] | None = None,
    *,
    sha1: str = "deadbeef",
    sha512: str = "",
) -> PluginVersionInfo:
    return PluginVersionInfo(
        version_id="ver-1",
        project_id="proj-1",
        name="EssentialsX",
        version_number=version_number,
        game_versions=["1.21"],
        loaders=loaders or ["paper"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/data/proj-1/ver-1/EssentialsX.jar",
                filename=filename,
                size_bytes=1024,
                sha1=sha1,
                sha512=sha512,
                primary=True,
            )
        ],
        date_published="2025-01-01T00:00:00Z",
    )


class _FakeInstallProvider:
    name = "modrinth"

    def __init__(
        self,
        version: PluginVersionInfo | None = None,
        jar_bytes: bytes | None = None,
    ) -> None:
        self._version = version
        self._jar_bytes = jar_bytes
        self.downloaded_url: str | None = None

    async def get_project_versions(self, _project_id: str, **_kwargs: object) -> PluginVersionsPage:
        return PluginVersionsPage(
            items=[self._version] if self._version else [],
            total=1 if self._version else 0,
        )

    async def get_version(self, _version_id: str) -> PluginVersionInfo:
        assert self._version is not None
        return self._version

    async def get_project(self, _project_id: str) -> object:
        class _Proj:
            icon_url = None

        return _Proj()

    async def download(
        self,
        url: str,
        expected_sha1: str | None = None,
        expected_sha512: str | None = None,
    ) -> bytes:
        del expected_sha1, expected_sha512
        self.downloaded_url = url
        if self._jar_bytes is not None:
            return self._jar_bytes
        return _make_jar_bytes(
            {"plugin.yml": "name: EssentialsX\nversion: 2.21.0\nmain: com.example.Main\n"}
        )


async def _create_server(
    server_id: str, root_path: str, server_type: ServerType = ServerType.PAPER
) -> None:
    deployment = ServerDeployment(
        location_type=LocationType.LOCAL,
        root_path=root_path,
        working_directory=".",
    )
    async with database.session_factory() as session:
        server = Server.create(
            server_id=ServerId(server_id),
            name=f"Server {server_id}",
            server_type=server_type,
            minecraft_version=MinecraftVersion.parse("1.21"),
            memory=MemoryAllocation(1024, 2048),
            java_args=JavaArguments(),
            properties=ServerProperties(port=PortNumber(25565)),
            deployment=deployment,
        )
        await SQLServerRepository(session).save(server)
        await session.commit()


class TestInstallModrinthPlugin:
    async def test_install_paper_plugin_and_non_semver_version(
        self, event_bus: EventBus, tmp_path: Path
    ) -> None:
        await _create_server("srv-mr-1", str(tmp_path / "srv-mr-1"))
        provider = _FakeInstallProvider(_version(version_number="v2.21-RC1"))
        res = await InstallModrinthPluginHandler(event_bus, provider=provider).handle(
            InstallModrinthPluginCommand(server_id="srv-mr-1", project_id="proj-1")
        )
        assert res.success is True
        assert res.data["source"] == "modrinth"
        assert res.data["filename"] == "EssentialsX.jar"
        assert provider.downloaded_url is not None

        async with database.session_factory() as session:
            plugin = await SQLPluginRepository(session).get(PluginId(res.data["plugin_id"]))
            assert plugin.display_version == "v2.21-RC1"
            assert plugin.external_project_id == "proj-1"
            assert plugin.checksum == "deadbeef"

    async def test_install_routes_to_mods_for_fabric(
        self, event_bus: EventBus, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "srv-mr-fab"
        await _create_server("srv-mr-fab", str(srv_dir), ServerType.FABRIC)
        jar = _make_jar_bytes(
            {"fabric.mod.json": '{"id": "mod", "name": "Downloaded Mod", "version": "1.0.0"}'}
        )
        provider = _FakeInstallProvider(
            _version(version_number="1.0.0", filename="mod.jar", loaders=["fabric"]),
            jar_bytes=jar,
        )
        res = await InstallModrinthPluginHandler(event_bus, provider=provider).handle(
            InstallModrinthPluginCommand(
                server_id="srv-mr-fab",
                project_id="proj-1",
                version_id="ver-1",
                minecraft_version="1.21",
            )
        )
        assert res.success is True
        assert res.data["loader"] == "fabric"
        assert (srv_dir / "mods" / "mod.jar").exists()
        assert not (srv_dir / "plugins" / "mod.jar").exists()

    async def test_install_rejects_invalid_states_and_payloads(
        self, event_bus: EventBus, tmp_path: Path
    ) -> None:
        # No deployment
        await _create_server("srv-mr-nodep", str(tmp_path / "srv-mr-nodep"))
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            srv = await repo.get(ServerId("srv-mr-nodep"))
            srv.update_deployment(
                ServerDeployment(
                    location_type=LocationType.LOCAL, root_path="", working_directory="."
                )
            )
            await repo.save(srv)
            await session.commit()
        res_nodep = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version())
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-nodep", project_id="proj-1"))
        assert res_nodep.success is False and res_nodep.error_code == "NO_DEPLOYMENT"

        # Vanilla unsupported
        await _create_server("srv-mr-van", str(tmp_path / "srv-mr-van"), ServerType.VANILLA)
        res_van = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version())
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-van", project_id="proj-1"))
        assert res_van.success is False and res_van.error_code == "PLUGINS_UNSUPPORTED"

        # No compatible version / incompatible explicit version
        srv_dir = tmp_path / "srv-mr-checks"
        await _create_server("srv-mr-checks", str(srv_dir))
        res_nover = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(None)
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-checks", project_id="proj-1"))
        assert res_nover.error_code == "NO_COMPATIBLE_VERSION"

        res_incompat = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version(loaders=["fabric"]))
        ).handle(
            InstallModrinthPluginCommand(
                server_id="srv-mr-checks", project_id="proj-1", version_id="ver-1"
            )
        )
        assert res_incompat.error_code == "NO_COMPATIBLE_VERSION"

        # Path traversal filename, invalid extension, missing checksums
        res_trav = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version(filename="../../../etc/evil.jar"))
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-checks", project_id="proj-1"))
        assert res_trav.error_code == "INVALID_FILENAME"

        res_ext = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version(filename="malicious.sh"))
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-checks", project_id="proj-1"))
        assert res_ext.error_code == "INVALID_FILENAME"

        res_hash = await InstallModrinthPluginHandler(
            event_bus, provider=_FakeInstallProvider(_version(sha1="", sha512=""))
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-checks", project_id="proj-1"))
        assert res_hash.error_code == "DOWNLOAD_FAILED"

        # Fabric-only JAR bytes rejected before disk write on Paper even if tagged paper
        fabric_bytes = _make_jar_bytes(
            {"fabric.mod.json": '{"id": "fabric-only", "name": "FabricOnly", "version": "1.0.0"}'}
        )
        res_leak = await InstallModrinthPluginHandler(
            event_bus,
            provider=_FakeInstallProvider(
                _version(filename="FabricOnly.jar"), jar_bytes=fabric_bytes
            ),
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-checks", project_id="proj-1"))
        assert res_leak.error_code == "NO_COMPATIBLE_VERSION"
        assert not (srv_dir / "plugins" / "FabricOnly.jar").exists()

    async def test_universal_jar_records_compatible_loader_on_paper(
        self, event_bus: EventBus, tmp_path: Path
    ) -> None:
        await _create_server("srv-mr-univ", str(tmp_path / "srv-mr-univ"), ServerType.PAPER)
        univ_bytes = _make_jar_bytes(
            {
                "fabric.mod.json": '{"id": "viaversion", "name": "ViaVersion", "version": "5.0.0"}',
                "plugin.yml": "name: ViaVersion\nversion: 5.0.0\nmain: com.viaversion.ViaPlugin\n",
            }
        )
        res = await InstallModrinthPluginHandler(
            event_bus,
            provider=_FakeInstallProvider(
                _version(filename="ViaVersion.jar", loaders=["fabric", "paper", "spigot"]),
                jar_bytes=univ_bytes,
            ),
        ).handle(InstallModrinthPluginCommand(server_id="srv-mr-univ", project_id="proj-1"))
        assert res.success is True
        assert res.data["loader"] in ("paper", "spigot", "bukkit")
        assert res.data["loader"] != "fabric"

    async def test_install_rejects_client_only_mod_by_project_and_jar_without_writing_disk(
        self, event_bus: EventBus, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "srv-mr-client-reject"
        await _create_server("srv-mr-client-reject", str(srv_dir), ServerType.FABRIC)

        class _ClientOnlyProjectProvider(_FakeInstallProvider):
            async def get_project(self, _project_id: str) -> object:
                class _Proj:
                    title = "Zoomify"
                    icon_url = None
                    server_side = "unsupported"

                return _Proj()

        res_proj = await InstallModrinthPluginHandler(
            event_bus,
            provider=_ClientOnlyProjectProvider(
                _version(filename="zoomify.jar", loaders=["fabric"]),
            ),
        ).handle(
            InstallModrinthPluginCommand(
                server_id="srv-mr-client-reject", project_id="zoomify"
            )
        )
        assert res_proj.success is False
        assert res_proj.error_code == "CLIENT_ONLY_MOD"
        assert "client-only mod" in (res_proj.error or "")
        assert not (srv_dir / "mods" / "zoomify.jar").exists()

        # Fallback when get_project raises / omits server_side: JAR metadata still blocks
        sodium_bytes = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "sodium",
                        "name": "Sodium",
                        "version": "0.6.0",
                        "environment": "client",
                    }
                )
            }
        )
        res_jar = await InstallModrinthPluginHandler(
            event_bus,
            provider=_FakeInstallProvider(
                _version(filename="sodium.jar", loaders=["fabric"]),
                jar_bytes=sodium_bytes,
            ),
        ).handle(
            InstallModrinthPluginCommand(
                server_id="srv-mr-client-reject", project_id="sodium"
            )
        )
        assert res_jar.success is False
        assert res_jar.error_code == "CLIENT_ONLY_MOD"
        assert not (srv_dir / "mods" / "sodium.jar").exists()
