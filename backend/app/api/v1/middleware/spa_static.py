"""Pure ASGI middleware for single-process production SPA static serving.

Serves built Vite assets (e.g. ``frontend/dist``) and client-side SPA routes on
the same port as FastAPI without registering catch-all routes in ``app.routes``
(preserving route/permission contract verification).
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path
from urllib.parse import unquote

from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.config import ConfigFactory

_RESERVED_EXACT_PATHS: frozenset[str] = frozenset(
    {"/api", "/ws", "/health", "/metrics", "/docs", "/redoc", "/openapi.json"}
)
_RESERVED_PREFIXES: tuple[str, ...] = (
    "/api/",
    "/ws/",
    "/docs/",
    "/redoc/",
    "/.well-known/",
)
_ASSET_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".js",
        ".mjs",
        ".css",
        ".map",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
        ".ico",
        ".webp",
        ".woff",
        ".woff2",
        ".ttf",
        ".eot",
        ".json",
        ".txt",
        ".xml",
        ".wasm",
    }
)
_DISABLE_TOKENS: frozenset[str] = frozenset({"none", "off", "disabled", "false", "0"})

_INLINE_SCRIPT_RE = re.compile(
    rb"<script(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)


def _script_hashes(html_bytes: bytes) -> list[str]:
    hashes: list[str] = []
    for match in _INLINE_SCRIPT_RE.finditer(html_bytes):
        # HTML parsing normalizes line endings before the browser checks CSP.
        script = match.group(1).replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        digest = hashlib.sha256(script).digest()
        hashes.append(f"'sha256-{base64.b64encode(digest).decode('ascii')}'")
    return hashes


def build_content_security_policy(html_bytes: bytes) -> str:
    """Build the SPA document CSP, hashing any inline scripts from the served HTML."""
    script_sources = " ".join(["'self'", *_script_hashes(html_bytes)])
    return "; ".join(
        [
            "default-src 'self'",
            f"script-src {script_sources}",
            "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob: https:",
            "font-src 'self' data:",
            "connect-src 'self' ws: wss:",
            "object-src 'none'",
            "base-uri 'self'",
            "frame-ancestors 'none'",
        ]
    )


def html_security_headers(html_bytes: bytes) -> dict[str, str]:
    return {
        "Content-Security-Policy": build_content_security_policy(html_bytes),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
    }


def resolve_static_dir(explicit: str | Path | None = None) -> Path | None:
    """Resolve a built SPA directory containing ``index.html``, or ``None``."""
    if isinstance(explicit, str) and explicit.strip().lower() in _DISABLE_TOKENS:
        return None

    env_val = (
        os.environ.get("ONX_STATIC_DIR") or os.environ.get("MCS_STATIC_DIR") or ""
    ).strip()
    if explicit is None and env_val.lower() in _DISABLE_TOKENS:
        return None

    candidates: list[Path] = []
    if explicit is not None and str(explicit).strip():
        candidates.append(Path(explicit))
    else:
        configured = env_val or ConfigFactory.global_settings().static_dir.strip()
        if configured:
            candidates.append(Path(configured))
        else:
            repo_dist = Path(__file__).resolve().parents[5] / "frontend" / "dist"
            cwd_static = Path.cwd() / "static"
            cwd_parent_dist = Path.cwd().parent / "frontend" / "dist"
            candidates.extend([repo_dist, cwd_static, cwd_parent_dist])

    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved.is_dir() and (resolved / "index.html").is_file():
            return resolved
    return None


def _is_reserved_backend_path(path: str) -> bool:
    return path in _RESERVED_EXACT_PATHS or any(path.startswith(p) for p in _RESERVED_PREFIXES)


_MISSING_BUNDLE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ONX Manager UI is not built</title>
  <style>
    body { font-family: system-ui, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
    main { max-width: 42rem; margin: 12vh auto; padding: 0 1.5rem; }
    code { background: #1e293b; border-radius: 0.25rem; padding: 0.15rem 0.35rem; }
    a { color: #7dd3fc; }
  </style>
</head>
<body>
  <main>
    <h1>ONX Manager UI is not built</h1>
    <p>The backend is running, but <code>frontend/dist/index.html</code> is missing.</p>
    <p>Install Node.js 22 LTS, then run:</p>
    <p><code>npm --prefix frontend ci &amp;&amp; npm --prefix frontend run build</code></p>
    <p>After the build completes, reload this page. The API remains available under
      <a href="/docs">/docs</a> when enabled.</p>
  </main>
</body>
</html>
"""


class SpaStaticMiddleware:
    """Serve static SPA files and HTML fallback when a built bundle is present."""

    def __init__(self, app: ASGIApp, static_dir: Path | str | None = None) -> None:
        self.app = app
        self._root = resolve_static_dir(static_dir)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        method = str(scope.get("method", "GET")).upper()
        if method not in ("GET", "HEAD"):
            await self.app(scope, receive, send)
            return

        raw_path = str(scope.get("path", "/"))
        if _is_reserved_backend_path(raw_path):
            await self.app(scope, receive, send)
            return

        if self._root is None:
            resp = HTMLResponse(
                _MISSING_BUNDLE_HTML,
                status_code=503,
                headers={
                    "Cache-Control": "no-store",
                    **html_security_headers(_MISSING_BUNDLE_HTML.encode("utf-8")),
                },
            )
            await resp(scope, receive, send)
            return

        raw_wire_bytes = scope.get("raw_path") or b""
        raw_wire = (
            raw_wire_bytes.decode("latin-1", errors="ignore")
            if isinstance(raw_wire_bytes, (bytes, bytearray))
            else str(raw_wire_bytes)
        )
        decoded_path = unquote(raw_path)
        decoded_wire = unquote(raw_wire)
        if (
            "\x00" in decoded_path
            or "\x00" in decoded_wire
            or ".." in decoded_path.split("/")
            or ".." in decoded_wire.split("/")
            or "\\" in decoded_path
        ):
            resp = JSONResponse({"detail": "Not found"}, status_code=404)
            await resp(scope, receive, send)
            return

        rel = raw_path.lstrip("/")
        if rel:
            candidate = (self._root / rel).resolve()
            if candidate != self._root and self._root not in candidate.parents:
                resp = JSONResponse({"detail": "Not found"}, status_code=404)
                await resp(scope, receive, send)
                return

            if candidate.is_file():
                cache = (
                    "public, max-age=31536000, immutable"
                    if rel.startswith("assets/")
                    else "no-cache"
                )
                headers = {"Cache-Control": cache}
                if candidate.suffix.lower() in {".html", ".htm"}:
                    try:
                        headers.update(html_security_headers(candidate.read_bytes()))
                    except OSError:
                        headers.update(html_security_headers(b""))
                resp = FileResponse(candidate, headers=headers)
                await resp(scope, receive, send)
                return

            if rel.startswith("assets/") or Path(rel).suffix.lower() in _ASSET_EXTENSIONS:
                resp = JSONResponse({"detail": "Static asset not found"}, status_code=404)
                await resp(scope, receive, send)
                return

        index_file = self._root / "index.html"
        try:
            index_bytes = index_file.read_bytes()
        except OSError:
            index_bytes = b""
        resp = FileResponse(
            index_file,
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-cache", **html_security_headers(index_bytes)},
        )
        await resp(scope, receive, send)
