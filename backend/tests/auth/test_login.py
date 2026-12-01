"""Authentication, JWT, password hashing, middleware, and SPA public serving tests."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
from starlette.requests import Request
from starlette.responses import Response

from app.api.deps import get_current_user
from app.api.errors import _error_response
from app.api.v1.middleware.auth import AuthMiddleware
from app.api.v1.middleware.request_id import RequestIDMiddleware
from app.api.v1.middleware.spa_static import SpaStaticMiddleware
from app.api.v1.schemas.common import ErrorResponse, PaginatedResponse
from app.core.config import AppSettings
from app.core.exceptions import AuthenticationError, SecurityPermissionError, TokenExpiredError
from app.core.security import decrypt_data, encrypt_data, hash_password, verify_password
from app.core.security_files import ensure_private_key_permissions
from app.main import create_app
from app.modules.auth.infrastructure import jwt as jwt_mod
from app.modules.auth.infrastructure.jwt import (
    _unb64,
    create_access_token,
    create_refresh_token,
    get_key_id,
    verify_access_token,
    verify_ws_token,
)
from tests.helpers import build_test_app, open_test_client, seed_system_state


class TestPasswordAndCrypto:
    def test_password_hash_salts_and_verifies(self) -> None:
        h1 = hash_password("SecurePass123!")
        h2 = hash_password("SecurePass123!")
        assert h1 != h2
        assert verify_password("SecurePass123!", h1) is True
        assert verify_password("WrongPassword", h1) is False
        assert verify_password("any", "invalid-format-no-salt") is False

    def test_password_handles_empty_and_long_inputs(self) -> None:
        empty_hash = hash_password("")
        assert verify_password("", empty_hash) is True
        assert verify_password("x", empty_hash) is False

        long_pw = "a" * 500
        long_hash = hash_password(long_pw)
        assert verify_password(long_pw, long_hash) is True
        assert verify_password("a" * 499, long_hash) is False

    def test_symmetric_encrypt_decrypt_and_wrong_key(self) -> None:
        key1 = Fernet.generate_key()
        key2 = Fernet.generate_key()
        ciphertext = encrypt_data(b"sensitive-secret", key1)
        assert ciphertext != b"sensitive-secret"
        assert decrypt_data(ciphertext, key1) == b"sensitive-secret"
        with pytest.raises(InvalidToken):
            decrypt_data(ciphertext, key2)


class TestJWTAndKeyPermissions:
    def test_access_token_roundtrip_kid_and_ws_verify(self) -> None:
        token = create_access_token(
            user_id="user_abc123",
            roles=["operator"],
            permissions=["server:read", "backup:create"],
        )
        header = json.loads(_unb64(token.split(".")[0]).decode())
        assert header["alg"] == "RS256"
        assert header["kid"] == get_key_id()

        claims = verify_access_token(token)
        assert claims["sub"] == "user_abc123"
        assert claims["roles"] == ["operator"]
        assert "server:read" in claims["permissions"]

        ws_claims = verify_ws_token(token)
        assert ws_claims["user_id"] == "user_abc123"
        assert {"server:read", "backup:create"}.issubset(ws_claims["permissions"])

    @pytest.mark.parametrize("bad_token", ["", "not-a-jwt", "part1.part2"])
    def test_rejects_malformed_tokens(self, bad_token: str) -> None:
        with pytest.raises(AuthenticationError):
            verify_access_token(bad_token)

    def test_rejects_expired_and_tampered_tokens(self) -> None:
        expired = create_access_token(user_id="u1", ttl_seconds=0)
        with pytest.raises(TokenExpiredError):
            verify_access_token(expired)

        valid = create_access_token(user_id="u1")
        parts = valid.split(".")
        with pytest.raises(AuthenticationError):
            verify_access_token(f"{parts[0]}.{parts[1]}.tamperedsig")

    def test_refresh_tokens_are_unique(self) -> None:
        t1 = create_refresh_token()
        t2 = create_refresh_token()
        assert len(t1) > 20
        assert t1 != t2

    def test_jwt_key_auto_creates_0600_and_reloads_stably(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_path = tmp_path / "config" / "jwt_private_key.pem"
        monkeypatch.delenv("ONX_JWT_PRIVATE_KEY", raising=False)
        monkeypatch.delenv("MCS_JWT_PRIVATE_KEY", raising=False)

        orig_priv, orig_pub, orig_kid = jwt_mod._private_key, jwt_mod._public_key, jwt_mod._key_id
        try:
            settings = AppSettings(jwt_private_key="", jwt_private_key_path=str(key_path))
            jwt_mod.init_jwt_from_settings(settings)
            assert key_path.is_file()
            first_bytes = key_path.read_bytes()
            if sys.platform != "win32":
                assert (key_path.stat().st_mode & 0o777) == 0o600

            jwt_mod.init_jwt_from_settings(settings)
            assert key_path.read_bytes() == first_bytes
        finally:
            jwt_mod._private_key, jwt_mod._public_key, jwt_mod._key_id = (
                orig_priv,
                orig_pub,
                orig_kid,
            )

    @pytest.mark.skipif(os.name != "posix", reason="POSIX file permission semantics")
    def test_key_permission_enforcement_and_bypass_flag(self, tmp_path: Path) -> None:
        key_file = tmp_path / "key.pem"
        key_file.write_bytes(b"dummy")
        os.chmod(key_file, 0o644)
        ensure_private_key_permissions(key_file)
        assert (key_file.stat().st_mode & 0o777) == 0o600

        os.chmod(key_file, 0o400)
        ensure_private_key_permissions(key_file)
        assert (key_file.stat().st_mode & 0o777) == 0o400

        os.chmod(key_file, 0o644)
        with patch("os.chmod", return_value=None):
            with pytest.raises(SecurityPermissionError):
                ensure_private_key_permissions(key_file, allow_insecure=False)
            ensure_private_key_permissions(key_file, allow_insecure=True)

    def test_key_permission_check_skips_on_windows(self, tmp_path: Path) -> None:
        key_file = tmp_path / "win_key.pem"
        key_file.write_bytes(b"dummy")
        with patch("app.core.security_files.os.name", "nt"):
            ensure_private_key_permissions(key_file)


class TestLoginAndRefreshFlow:
    @pytest.mark.asyncio
    async def test_login_logout_and_invalid_credentials(self) -> None:
        await seed_system_state(initialized=True, access_mode="LOCAL")
        async with open_test_client() as client:
            reg = await client.post(
                "/api/v1/users",
                json={"email": "flow@test.com", "password": "SecurePass1", "display_name": "Flow"},
            )
            assert reg.status_code == 201

            login = await client.post(
                "/api/v1/auth/login",
                json={"email": "flow@test.com", "password": "SecurePass1"},
            )
            assert login.status_code == 200
            data = login.json()
            assert data["token_type"] == "bearer"
            assert data["expires_in"] == 900

            servers = await client.get(
                "/api/v1/servers",
                headers={"Authorization": f"Bearer {data['access_token']}"},
            )
            assert servers.status_code == 200

            # Wrong password & unknown user both 401
            bad_pw = await client.post(
                "/api/v1/auth/login",
                json={"email": "flow@test.com", "password": "WrongPassword"},
            )
            assert bad_pw.status_code == 401
            ghost = await client.post(
                "/api/v1/auth/login",
                json={"email": "ghost@test.com", "password": "anypassword"},
            )
            assert ghost.status_code == 401

            # Missing/invalid bearer token rejected
            assert (await client.get("/api/v1/servers")).status_code == 401
            assert (
                await client.get("/api/v1/servers", headers={"Authorization": "Bearer invalid"})
            ).status_code == 401

            # Logout revokes refresh token
            logout = await client.post(
                "/api/v1/auth/logout",
                json={"refresh_token": data["refresh_token"]},
                headers={"Authorization": f"Bearer {data['access_token']}"},
            )
            assert logout.status_code == 200
            after_logout = await client.post(
                "/api/v1/auth/refresh",
                json={"refresh_token": data["refresh_token"]},
            )
            assert after_logout.status_code == 401

    @pytest.mark.asyncio
    async def test_refresh_rotates_token_and_blocks_concurrent_replay(self) -> None:
        await seed_system_state(initialized=True, access_mode="LOCAL")
        async with open_test_client() as client:
            await client.post(
                "/api/v1/users",
                json={"username": "rotator", "password": "Pass12345"},
            )
            login = await client.post(
                "/api/v1/auth/login",
                json={"username": "rotator", "password": "Pass12345"},
            )
            assert login.status_code == 200
            refresh_token = login.json()["refresh_token"]

            r1, r2 = await asyncio.gather(
                client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token}),
                client.post("/api/v1/auth/refresh", json={"refresh_token": refresh_token}),
            )
            assert sorted([r1.status_code, r2.status_code]) == [200, 401]
            winner = r1 if r1.status_code == 200 else r2
            assert winner.json()["refresh_token"] != refresh_token

            # Replaying the original token after rotation fails
            replay = await client.post(
                "/api/v1/auth/refresh", json={"refresh_token": refresh_token}
            )
            assert replay.status_code == 401

    @pytest.mark.asyncio
    async def test_get_current_user_masks_unexpected_exceptions(self) -> None:
        with patch(
            "app.api.deps.resolve_bearer_token",
            AsyncMock(side_effect=RuntimeError("Internal database credentials leaked")),
        ):
            with pytest.raises(HTTPException) as exc:
                await get_current_user(db=MagicMock(), authorization="Bearer valid_token")
            assert exc.value.status_code == 401
            assert exc.value.detail == "Authentication failed"
            assert "credentials" not in exc.value.detail


class TestMiddlewareAndSpaPublicServing:
    @pytest.mark.asyncio
    async def test_cors_outermost_and_preflight_bypasses_auth(self) -> None:
        app, _, _, _ = build_test_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            unauth = await client.get(
                "/api/v1/servers", headers={"Origin": "http://localhost:5173"}
            )
            assert unauth.status_code == 401
            assert unauth.headers.get("access-control-allow-origin") in (
                "*",
                "http://localhost:5173",
            )
            assert unauth.headers.get("access-control-allow-credentials") is None

            preflight = await client.options(
                "/api/v1/servers",
                headers={
                    "Origin": "http://localhost:5173",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert preflight.status_code != 401
            assert "access-control-allow-origin" in preflight.headers

            # Schedules gateway endpoint requires authentication
            auth_mw = AuthMiddleware(app=MagicMock())
            assert "/api/v1/schedules" not in auth_mw._public_routes
            assert (await client.get("/api/v1/schedules")).status_code == 401

    @pytest.mark.asyncio
    async def test_request_id_and_dual_envelope_schemas(self) -> None:
        captured: str | None = None

        async def _next(request: Request) -> Response:
            nonlocal captured
            captured = getattr(request.state, "request_id", None)
            return Response("ok", status_code=200)

        mw = RequestIDMiddleware(app=MagicMock())
        req = Request(
            {
                "type": "http",
                "method": "GET",
                "path": "/test",
                "headers": [(b"x-request-id", b"req-id-123")],
            }
        )
        resp = await mw.dispatch(req, _next)
        assert resp.headers["X-Request-ID"] == "req-id-123"
        assert captured == "req-id-123"

        body = json.loads(
            _error_response(
                status=400, error="Bad Request", code="INVALID_PAYLOAD", detail="Invalid payload"
            ).body
        )
        assert body["code"] == body["error_code"] == "INVALID_PAYLOAD"
        assert body["message"] == body["error"] == "Bad Request"
        assert body["details"] == body["detail"] == "Invalid payload"
        assert body["retryable"] is False

        p = PaginatedResponse(items=["a", "b"], total=10, page=1, page_size=2).model_dump()
        assert p["items"] == p["data"] == ["a", "b"]
        assert p["page_size"] == p["per_page"] == 2
        assert p["total_pages"] == 5

        err = ErrorResponse(code="NOT_FOUND", message="Missing").model_dump()
        assert err["error"] == "Missing" and err["error_code"] == "NOT_FOUND"

    @pytest.mark.asyncio
    async def test_spa_routes_never_require_auth_and_reject_traversal(self, tmp_path: Path) -> None:
        # Missing dist returns 503 (never 401)
        app_off = create_app(static_dir=tmp_path / "missing-dist")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app_off), base_url="http://test"
        ) as client:
            r = await client.get("/")
            assert r.status_code == 503
            assert "AUTHENTICATION_ERROR" not in r.text

        # Present dist serves SPA routes & assets without auth, rejects traversal, keeps /api safe
        dist = tmp_path / "dist"
        (dist / "assets").mkdir(parents=True)
        (dist / "index.html").write_text("<html>ONX_SPA_ROOT</html>", encoding="utf-8")
        (dist / "assets" / "app-123.js").write_text("console.log('onx');", encoding="utf-8")

        app = create_app(static_dir=dist)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            for path in ("/", "/setup", "/servers/srv-1/console"):
                resp = await client.get(path)
                assert resp.status_code == 200, path
                assert "ONX_SPA_ROOT" in resp.text

            js = await client.get("/assets/app-123.js")
            assert js.status_code == 200
            assert "immutable" in js.headers.get("cache-control", "")
            assert (await client.get("/assets/missing.js")).status_code == 404
            assert (await client.get("/%2e%2e/%2e%2e/etc/passwd")).status_code == 404
            assert (await client.get("/api/v1/servers")).status_code == 401

        # Raw ASGI scope traversal fails closed with 404
        async def _unused(_scope, _receive, _send) -> None:
            raise AssertionError("Should not fall through on traversal")

        mw = SpaStaticMiddleware(_unused, static_dir=dist)
        sent: list[dict] = []

        async def _send(msg: dict) -> None:
            sent.append(msg)

        async def _recv() -> dict:
            return {"type": "http.request", "body": b"", "more_body": False}

        await mw({"type": "http", "method": "GET", "path": "/../../etc/passwd"}, _recv, _send)
        assert sent[0]["status"] == 404
