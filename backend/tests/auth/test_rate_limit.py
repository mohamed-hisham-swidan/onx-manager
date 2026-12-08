"""Rate limiter proxy-aware IP resolution and exception contract tests."""

from __future__ import annotations

import pytest
from starlette.requests import Request

from app.api.v1.middleware.rate_limit import resolve_client_ip
from app.core.exceptions import RateLimitExceeded


def _req(peer: str, headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/v1/auth/login",
            "client": (peer, 12345),
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )


def test_trusted_proxy_honors_cf_and_rightmost_untrusted_xff() -> None:
    assert (
        resolve_client_ip(
            _req(
                "127.0.0.1",
                {"CF-Connecting-IP": "198.51.100.77", "X-Forwarded-For": "203.0.113.9"},
            )
        )
        == "198.51.100.77"
    )
    assert (
        resolve_client_ip(
            _req("172.18.0.3", {"X-Forwarded-For": "9.9.9.9, 203.0.113.42, 10.0.0.2"})
        )
        == "203.0.113.42"
    )


def test_untrusted_public_peer_cannot_spoof_forwarding_headers() -> None:
    assert (
        resolve_client_ip(
            _req(
                "198.51.100.10",
                {
                    "CF-Connecting-IP": "1.1.1.1",
                    "X-Forwarded-For": "2.2.2.2",
                    "X-Real-IP": "3.3.3.3",
                },
            )
        )
        == "198.51.100.10"
    )


def test_rate_limit_exceeded_preserves_message_and_details() -> None:
    exc = RateLimitExceeded(
        message="Upstream marketplace rate limit exceeded",
        details={"retry_after": 30},
    )
    assert exc.http_status == 429
    assert exc.message == "Upstream marketplace rate limit exceeded"
    assert exc.details["retry_after"] == 30


@pytest.mark.asyncio
async def test_trusted_proxy_ip_matches_login_audit_and_blocks_untrusted_spoofing() -> None:
    from sqlalchemy import select

    from app.core.persistence.db import database
    from app.core.security import hash_password
    from app.modules.auth.infrastructure.audit import AuditLogModel
    from tests.helpers import build_test_app, open_test_client, seed_system_state, seed_user

    await seed_system_state(initialized=True, access_mode="GLOBAL")
    await seed_user(
        "u-ip-audit",
        "ipuser",
        role="viewer",
        password_hash=hash_password("IpAuditPass123!"),
    )
    app, _, _, _ = build_test_app()

    # Trusted proxy peer (127.0.0.1): audit log records resolved client IP from X-Forwarded-For
    async with open_test_client(app, client_addr=("127.0.0.1", 50000)) as trusted:
        r1 = await trusted.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": "203.0.113.55"},
            json={"username": "ipuser", "password": "IpAuditPass123!"},
        )
        assert r1.status_code == 200

    # Untrusted public peer (198.51.100.10): spoofed X-Forwarded-For is ignored in audit log
    async with open_test_client(app, client_addr=("198.51.100.10", 50001)) as untrusted:
        r2 = await untrusted.post(
            "/api/v1/auth/login",
            headers={"X-Forwarded-For": "203.0.113.99", "CF-Connecting-IP": "1.2.3.4"},
            json={"username": "ipuser", "password": "IpAuditPass123!"},
        )
        assert r2.status_code == 200

    assert database._session_factory is not None
    async with database._session_factory() as sess:
        rows = list(
            (
                await sess.execute(
                    select(AuditLogModel)
                    .where(AuditLogModel.action == "user.login")
                    .order_by(AuditLogModel.id.asc())
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 2
        assert rows[0].ip_address == "203.0.113.55"
        assert rows[1].ip_address == "198.51.100.10"
