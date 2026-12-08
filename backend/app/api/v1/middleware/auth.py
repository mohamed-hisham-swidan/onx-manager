from __future__ import annotations

import logging
import re
from datetime import UTC, datetime
from typing import Any

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.auth_utils import authenticate_request, store_auth_context_on_request
from app.core.authorization import is_admin_or_owner_context
from app.core.browser_authority import (
    apply_no_store_headers,
    validate_browser_mutation_csrf,
)
from app.core.config import ConfigFactory
from app.core.exceptions import AuthenticationError, PermissionDenied
from app.core.local_auth import is_strict_loopback_request
from app.modules.auth.infrastructure.sessions import touch_session

logger = logging.getLogger(__name__)

_MUTATION_METHODS: frozenset[str] = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_PUBLIC_BROWSER_AUTH_MUTATIONS: frozenset[str] = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/logout",
    }
)

_NON_TOUCH_EXACT_PATHS: frozenset[str] = frozenset(
    {
        "/api/v1/auth/login",
        "/api/v1/auth/refresh",
        "/api/v1/auth/logout",
        "/api/v1/auth/ws-ticket",
        "/api/v1/ws/ticket",
    }
)


def _is_docs_path(path: str) -> bool:
    return (
        path in ("/docs", "/docs/oauth2-redirect", "/openapi.json", "/redoc")
        or path.startswith("/docs/")
        or path.startswith("/redoc/")
    )


def _should_touch_session(
    request: Request,
    response: Response,
    auth_ctx: dict[str, Any] | None,
) -> bool:
    """Return True only for meaningful authorized successful browser mutations."""
    if not auth_ctx or auth_ctx.get("auth_type") != "cookie":
        return False
    if not auth_ctx.get("session_id"):
        return False
    if request.method.upper() not in _MUTATION_METHODS:
        return False
    if not (200 <= response.status_code < 300):
        return False

    path = request.url.path
    if path in _NON_TOUCH_EXACT_PATHS:
        return False
    return not (path.endswith("/preflight") or path.startswith("/api/v1/health/"))


def _no_store_json(status_code: int, content: dict[str, Any]) -> JSONResponse:
    resp = JSONResponse(status_code=status_code, content=content)
    apply_no_store_headers(resp)
    return resp


class AuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app) -> None:
        super().__init__(app)
        self._public_routes: set[str] = {
            "/health",
            "/.well-known/jwks.json",
            "/api/v1/auth/login",
            "/api/v1/auth/refresh",
            "/api/v1/auth/logout",
            "/api/v1/setup/status",
            "/api/v1/setup/bootstrap",
            "/api/v1/invites/accept",
            "/api/v1/invites/verify",
        }
        self._public_post_only: set[str] = {
            "/api/v1/users",
        }
        self._public_post_patterns: tuple[re.Pattern[str], ...] = (
            re.compile(r"\A/api/v1/webhooks/github/[A-Za-z0-9][A-Za-z0-9_-]{0,63}\Z"),
        )

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method == "OPTIONS":
            return await call_next(request)

        path = request.url.path
        client_host = request.client.host if request.client else None

        if _is_docs_path(path):
            settings = ConfigFactory.global_settings()
            if settings.deployment_profile == "vps":
                return _no_store_json(404, {"detail": "Not found"})
            if not is_strict_loopback_request(client_host, request.headers):
                return _no_store_json(404, {"detail": "Not found"})
            return await call_next(request)

        # Static / SPA routes remain untouched.
        if path != "/metrics" and not path.startswith("/api/"):
            return await call_next(request)

        # Public browser auth mutation routes still require CSRF protection.
        if path in _PUBLIC_BROWSER_AUTH_MUTATIONS and request.method.upper() in _MUTATION_METHODS:
            settings = ConfigFactory.global_settings()
            try:
                validate_browser_mutation_csrf(request, settings)
            except PermissionDenied as e:
                return _no_store_json(
                    403,
                    {"error": e.message, "error_code": "PERMISSION_DENIED"},
                )

        if path in self._public_routes:
            response = await call_next(request)
            apply_no_store_headers(response)
            return response

        if request.method == "POST" and path in self._public_post_only:
            response = await call_next(request)
            apply_no_store_headers(response)
            return response

        if request.method == "POST" and any(
            pattern.fullmatch(path) for pattern in self._public_post_patterns
        ):
            ct = request.headers.get("content-type", "")
            if ct and "application/json" not in ct.lower():
                return _no_store_json(
                    415,
                    {
                        "error": "Content-Type must be application/json",
                        "error_code": "VALIDATION_ERROR",
                    },
                )
            response = await call_next(request)
            apply_no_store_headers(response)
            return response

        if request.method in ("POST", "PUT", "PATCH") and path not in self._public_routes:
            ct = request.headers.get("content-type", "").lower()
            if ct and "application/json" not in ct and "multipart/form-data" not in ct:
                return _no_store_json(
                    415,
                    {
                        "error": "Content-Type must be application/json or multipart/form-data",
                        "error_code": "VALIDATION_ERROR",
                    },
                )

        from app.core.persistence.db import database

        if database._session_factory is None:
            return _no_store_json(
                503,
                {
                    "error": "Database not initialized",
                    "error_code": "SERVICE_UNAVAILABLE",
                },
            )

        settings = ConfigFactory.global_settings()
        try:
            async with database.session_factory() as db:
                auth_ctx = await authenticate_request(
                    request,
                    db,
                    settings=settings,
                    now=datetime.now(UTC),
                )
        except PermissionDenied as e:
            return _no_store_json(
                403,
                {"error": e.message, "error_code": "PERMISSION_DENIED"},
            )
        except AuthenticationError as e:
            return _no_store_json(
                401,
                {"error": e.message, "error_code": "AUTHENTICATION_ERROR"},
            )
        except Exception as exc:
            logger.error("Authentication lookup failed: error_type=%s", type(exc).__name__)
            return _no_store_json(
                401,
                {
                    "error": "Authentication failed",
                    "error_code": "AUTHENTICATION_ERROR",
                },
            )

        store_auth_context_on_request(request, auth_ctx)

        if path == "/metrics" and not is_admin_or_owner_context(auth_ctx):
            return _no_store_json(
                403,
                {
                    "error": "Admin or Owner access required for /metrics",
                    "error_code": "PERMISSION_DENIED",
                },
            )

        response = await call_next(request)
        apply_no_store_headers(response)

        if _should_touch_session(request, response, auth_ctx):
            try:
                async with database.session_factory() as touch_db:
                    await touch_session(
                        touch_db,
                        str(auth_ctx["session_id"]),
                        now=datetime.now(UTC),
                    )
                    await touch_db.commit()
            except Exception as exc:
                logger.warning("Session idle touch failed: error_type=%s", type(exc).__name__)

        return response
