"""Regression tests: frontend/static routes must never require Bearer auth."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from app.main import create_app


@pytest.mark.asyncio
async def test_root_without_auth_is_not_authentication_error_when_dist_missing(
    tmp_path: Path,
) -> None:
    app = create_app(static_dir=tmp_path / "missing-dist")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        resp = await client.get("/")

    assert resp.status_code != 401
    assert resp.status_code == 503
    assert "AUTHENTICATION_ERROR" not in resp.text
    assert "not built" in resp.text.lower()


@pytest.mark.asyncio
async def test_spa_and_static_routes_without_auth_never_return_authentication_error(
    tmp_path: Path,
) -> None:
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<html><body>ONX_SPA_ROOT</body></html>", encoding="utf-8")
    (assets / "app.js").write_text("console.log('onx');", encoding="utf-8")

    app = create_app(static_dir=dist)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        for path in (
            "/",
            "/setup",
            "/servers/srv-1/console",
            "/assets/app.js",
            "/favicon.ico",
        ):
            resp = await client.get(path)
            assert resp.status_code != 401, path
            assert "AUTHENTICATION_ERROR" not in resp.text, path

        root = await client.get("/")
        assert root.status_code == 200
        assert "ONX_SPA_ROOT" in root.text

        asset = await client.get("/assets/app.js")
        assert asset.status_code == 200
        assert "console.log('onx')" in asset.text

        # The API surface must remain protected.
        protected = await client.get("/api/v1/servers")
        assert protected.status_code == 401
        assert protected.json()["error_code"] == "AUTHENTICATION_ERROR"
