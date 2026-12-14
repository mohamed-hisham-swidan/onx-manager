"""SPA document security headers served by the static middleware."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any

import pytest

from app.api.v1.middleware.spa_static import SpaStaticMiddleware, build_content_security_policy

INLINE_SCRIPT = (
    "\n      (function() {\n"
    "        try { document.documentElement.dataset.mode = 'dark'; } catch (e) {}\n"
    "      })();\n    "
)


def _expected_hash(html: str) -> str:
    match = re.search(r"<script>(.*?)</script>", html, re.DOTALL)
    assert match is not None
    digest = hashlib.sha256(match.group(1).encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"


async def _call_middleware(mw: SpaStaticMiddleware, path: str) -> tuple[int, dict[str, str], bytes]:
    sent: list[MutableMapping[str, Any]] = []

    async def _send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    async def _receive() -> MutableMapping[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "method": "GET",
        "path": path,
        "headers": [],
        "asgi": {"version": "3.0", "spec_version": "2.4"},
    }
    await mw(scope, _receive, _send)
    status = int(sent[0]["status"])
    headers = {
        key.decode("latin-1").lower(): value.decode("latin-1")
        for key, value in sent[0].get("headers", [])
    }
    body = b"".join(
        bytes(message.get("body", b""))
        for message in sent
        if message["type"] == "http.response.body"
    )
    return status, headers, body


@pytest.fixture()
def dist_dir(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    html = (
        "<!doctype html>\n<html><head><title>ONX</title>"
        f"<script>{INLINE_SCRIPT}</script>"
        '<script type="module" crossorigin src="/assets/app.js"></script>'
        "</head><body><div id=\"root\"></div></body></html>\n"
    )
    (dist / "index.html").write_text(html, encoding="utf-8")
    (dist / "assets" / "app.js").write_text("console.log('onx');", encoding="utf-8")
    return dist


async def test_spa_document_has_csp_with_inline_hash_and_security_headers(
    dist_dir: Path,
) -> None:
    async def _unused(_scope, _receive, _send) -> None:
        raise AssertionError("SPA paths must be served by the middleware")

    mw = SpaStaticMiddleware(_unused, static_dir=dist_dir)
    html = (dist_dir / "index.html").read_text(encoding="utf-8")
    expected_hash = _expected_hash(html)

    for path in ("/", "/index.html", "/servers/srv-1/console"):
        status, headers, body = await _call_middleware(mw, path)
        assert status == 200, path
        assert b"ONX" in body or body
        csp = headers.get("content-security-policy", "")
        assert "default-src 'self'" in csp
        assert "object-src 'none'" in csp
        assert "base-uri 'self'" in csp
        assert "frame-ancestors 'none'" in csp
        assert "connect-src 'self' ws: wss:" in csp
        assert "style-src 'self' 'unsafe-inline'" in csp
        assert "img-src 'self' data: blob: https:" in csp
        assert "font-src 'self' data:" in csp
        assert expected_hash in csp
        script_directive = next(
            part.strip() for part in csp.split(";") if part.strip().startswith("script-src")
        )
        assert "'unsafe-inline'" not in script_directive
        assert headers.get("x-content-type-options") == "nosniff"
        assert headers.get("referrer-policy") == "no-referrer"
        assert headers.get("x-frame-options") == "DENY"


async def test_spa_csp_is_not_added_to_reserved_backend_paths(dist_dir: Path) -> None:
    async def _inner(_scope, _receive, send) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/html; charset=utf-8")],
            }
        )
        await send(
            {"type": "http.response.body", "body": b"docs", "more_body": False}
        )

    mw = SpaStaticMiddleware(_inner, static_dir=dist_dir)
    status, headers, body = await _call_middleware(mw, "/docs")
    assert status == 200
    assert body == b"docs"
    assert "content-security-policy" not in headers


def test_csp_equivalent_for_lf_crlf_and_cr_inline_scripts() -> None:
    lf_html = "<html><head><script>line1\nline2\nline3</script></head></html>"
    crlf_html = lf_html.replace("\n", "\r\n")
    cr_html = lf_html.replace("\n", "\r")

    lf_csp = build_content_security_policy(lf_html.encode("utf-8"))
    assert build_content_security_policy(crlf_html.encode("utf-8")) == lf_csp
    assert build_content_security_policy(cr_html.encode("utf-8")) == lf_csp
    assert _expected_hash(lf_html) in lf_csp


async def test_missing_bundle_html_also_has_security_headers(tmp_path: Path) -> None:
    async def _unused(_scope, _receive, _send) -> None:
        raise AssertionError("missing bundle must be served by the middleware")

    mw = SpaStaticMiddleware(_unused, static_dir=tmp_path / "does-not-exist")
    status, headers, _body = await _call_middleware(mw, "/")
    assert status == 503
    assert "default-src 'self'" in headers.get("content-security-policy", "")
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("referrer-policy") == "no-referrer"
