"""Rate limiter proxy-aware IP resolution and exception contract tests."""

from __future__ import annotations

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
