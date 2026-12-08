"""Canonical browser authority, Origin/CSRF validation, and cookie helpers.

Shared between HTTP routes/middleware and WebSocket handshakes via Starlette's
``HTTPConnection`` abstraction. All checks are fail-closed.
"""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from starlette.requests import HTTPConnection
from starlette.responses import Response

from app.api.v1.middleware.rate_limit import is_trusted_proxy_ip
from app.core.exceptions import PermissionDenied

if TYPE_CHECKING:
    from app.core.config import AppSettings

ACCESS_COOKIE_NAME = "onx_access"
REFRESH_COOKIE_NAME = "onx_refresh"
ACCESS_COOKIE_PATH = "/"
REFRESH_COOKIE_PATH = "/api/v1/auth"

INTENT_HEADER_NAME = "X-ONX-Intent"
INTENT_HEADER_VALUE = "1"

SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})

KNOWN_PROXY_HEADERS: frozenset[str] = frozenset(
    {
        "forwarded",
        "x-real-ip",
        "cf-connecting-ip",
        "true-client-ip",
        "x-client-ip",
        "x-original-host",
        "x-original-url",
        "x-rewrite-url",
        "via",
    }
)

_HOSTNAME_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


@dataclass(frozen=True)
class RequestAuthority:
    effective_scheme: str
    host: str
    port: int | None
    canonical_origin: str
    is_https: bool
    is_loopback_host: bool
    is_trusted_proxy: bool
    has_proxy_headers: bool
    configured_panel_origin: str | None


def _is_valid_hostname(hostname: str) -> bool:
    if not hostname or len(hostname) > 253 or "*" in hostname:
        return False
    if hostname == "localhost":
        return True
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    if hostname.endswith("."):
        return False
    labels = hostname.split(".")
    return all(_HOSTNAME_LABEL_RE.match(label) is not None for label in labels)


def _is_loopback_host(hostname: str) -> bool:
    lowered = hostname.strip().lower()
    if lowered.startswith("[") and lowered.endswith("]"):
        lowered = lowered[1:-1]
    if lowered == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(lowered)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _format_origin(scheme: str, host: str, port: int | None) -> str:
    formatted_host = f"[{host}]" if ":" in host and not host.startswith("[") else host
    default_port = 443 if scheme == "https" else 80
    if port is None or port == default_port:
        return f"{scheme}://{formatted_host}"
    return f"{scheme}://{formatted_host}:{port}"


def validate_canonical_origin(raw: str) -> str:
    """Validate and canonicalize an origin string.

    Rejects paths (including ``/``), credentials, query strings, fragments,
    wildcards, whitespace, and non-HTTP(S) schemes.
    """
    if not isinstance(raw, str):
        raise ValueError("Origin must be a string")
    if not raw or raw != raw.strip() or any(ch.isspace() for ch in raw):
        raise ValueError("Origin must not be empty or contain whitespace")
    if "*" in raw:
        raise ValueError("Wildcard origins are not permitted")
    if "?" in raw or "#" in raw:
        raise ValueError("Origin must not include query or fragment")

    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("Origin scheme must be http or https")
    if not parsed.netloc:
        raise ValueError("Origin must include a host")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise ValueError("Origin must not include credentials")
    if parsed.path != "":
        raise ValueError("Origin must not include a path")
    if parsed.query != "" or parsed.fragment != "":
        raise ValueError("Origin must not include query or fragment")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Origin contains an invalid port") from exc
    if port is not None and not (1 <= port <= 65535):
        raise ValueError("Origin port must be between 1 and 65535")

    hostname = (parsed.hostname or "").lower()
    if not _is_valid_hostname(hostname):
        raise ValueError(f"Origin contains an invalid hostname: {hostname!r}")

    return _format_origin(scheme, hostname, port)


def parse_origin_header(raw: str | None) -> str | None:
    """Parse an HTTP Origin header into canonical form, or None if invalid."""
    if not raw or raw.strip().lower() == "null":
        return None
    try:
        return validate_canonical_origin(raw)
    except ValueError:
        return None


def _iter_raw_headers(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
) -> list[tuple[str, str]]:
    if isinstance(source, HTTPConnection):
        raw_headers = source.scope.get("headers") or []
        return [
            (k.decode("latin-1").lower(), v.decode("latin-1"))
            for k, v in raw_headers
        ]
    if isinstance(source, Mapping):
        return [(str(k).lower(), str(v)) for k, v in source.items()]
    out: list[tuple[str, str]] = []
    for k, v in source:
        k_str = k.decode("latin-1").lower() if isinstance(k, bytes) else str(k).lower()
        v_str = v.decode("latin-1") if isinstance(v, bytes) else str(v)
        out.append((k_str, v_str))
    return out


def _get_header_values(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
    header_name: str,
) -> list[str]:
    target = header_name.lower()
    return [v for k, v in _iter_raw_headers(source) if k == target]


def has_any_proxy_headers(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
) -> bool:
    """Return True if any X-Forwarded-* or known reverse-proxy header is present."""
    for name, _ in _iter_raw_headers(source):
        if name.startswith("x-forwarded-") or name in KNOWN_PROXY_HEADERS:
            return True
    return False


def parse_authority_value(raw_host: str) -> tuple[str, int | None] | None:
    """Strictly parse a single Host / authority header value."""
    if not raw_host or raw_host != raw_host.strip():
        return None
    if any(ch in raw_host for ch in (" ", "\t", ",", "@", "/", "?", "#", "*", "\\")):
        return None

    host_part: str
    port: int | None = None
    if raw_host.startswith("["):
        end_bracket = raw_host.find("]")
        if end_bracket == -1:
            return None
        host_part = raw_host[1:end_bracket].lower()
        if ":" not in host_part or "%" in host_part:
            return None
        remainder = raw_host[end_bracket + 1 :]
        if remainder:
            if not remainder.startswith(":"):
                return None
            port_str = remainder[1:]
            if not (1 <= len(port_str) <= 5 and port_str.isascii() and port_str.isdigit()):
                return None
            port = int(port_str)
    elif ":" in raw_host:
        if raw_host.count(":") > 1:
            return None
        host_part, port_str = raw_host.rsplit(":", 1)
        host_part = host_part.lower()
        if not (1 <= len(port_str) <= 5 and port_str.isascii() and port_str.isdigit()):
            return None
        port = int(port_str)
    else:
        host_part = raw_host.lower()

    if port is not None and not (1 <= port <= 65535):
        return None
    if not _is_valid_hostname(host_part):
        return None
    return host_part, port


def parse_sole_host(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
) -> tuple[str, int | None] | None:
    """Parse the sole HTTP Host header; fail closed if missing, duplicate, or invalid."""
    values = _get_header_values(source, "host")
    if len(values) != 1:
        return None
    return parse_authority_value(values[0])


def has_valid_intent_header(
    source: HTTPConnection | Mapping[str, str] | Iterable[tuple[bytes, bytes]],
) -> bool:
    """Return True iff the sole X-ONX-Intent header equals ``1``."""
    values = _get_header_values(source, INTENT_HEADER_NAME)
    return len(values) == 1 and values[0].strip() == INTENT_HEADER_VALUE


def _normalize_scheme(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = raw.strip().lower()
    if cleaned in ("http", "ws"):
        return "http"
    if cleaned in ("https", "wss"):
        return "https"
    return None


def _get_configured_panel_origin(settings: AppSettings) -> str | None:
    raw = (getattr(settings, "panel_origin", "") or "").strip()
    if not raw:
        return None
    return validate_canonical_origin(raw)


def _get_verified_bind_port() -> int:
    from app.core import config as config_mod

    if config_mod._ACTIVE_PANEL_BIND_PORT is not None:
        return int(config_mod._ACTIVE_PANEL_BIND_PORT)
    _, configured_port = config_mod.get_panel_bind()
    return int(configured_port)


def resolve_request_authority(
    connection: HTTPConnection,
    settings: AppSettings | None = None,
) -> RequestAuthority | None:
    """Resolve the canonical request authority from an HTTPConnection.

    Fails closed (returns ``None``) on missing/duplicate/invalid Host headers,
    malformed trusted forwarding headers, or mismatch against ``ONX_PANEL_ORIGIN``.
    """
    from app.core.config import ConfigFactory

    cfg = settings or ConfigFactory.global_settings()
    sole_host = parse_sole_host(connection)
    if sole_host is None:
        return None

    peer_host = connection.client.host if connection.client else ""
    trusted_proxy = is_trusted_proxy_ip(peer_host) if peer_host else False
    proxy_headers_present = has_any_proxy_headers(connection)

    effective_scheme = _normalize_scheme(connection.url.scheme)
    if effective_scheme is None:
        return None

    host, port = sole_host

    if trusted_proxy:
        xfp_values = _get_header_values(connection, "x-forwarded-proto")
        if len(xfp_values) > 1:
            return None
        if len(xfp_values) == 1:
            if "," in xfp_values[0]:
                return None
            forwarded_scheme = _normalize_scheme(xfp_values[0])
            if forwarded_scheme is None:
                return None
            effective_scheme = forwarded_scheme

    canonical_origin = _format_origin(effective_scheme, host, port)

    try:
        configured_origin = _get_configured_panel_origin(cfg)
    except ValueError:
        return None

    if configured_origin is not None and canonical_origin != configured_origin:
        return None

    return RequestAuthority(
        effective_scheme=effective_scheme,
        host=host,
        port=port,
        canonical_origin=canonical_origin,
        is_https=(effective_scheme == "https"),
        is_loopback_host=_is_loopback_host(host),
        is_trusted_proxy=trusted_proxy,
        has_proxy_headers=proxy_headers_present,
        configured_panel_origin=configured_origin,
    )


def require_valid_browser_authority(
    connection: HTTPConnection,
    settings: AppSettings | None = None,
) -> RequestAuthority:
    """Enforce deployment-profile browser authority rules (fail closed)."""
    from app.core.config import ConfigFactory

    cfg = settings or ConfigFactory.global_settings()
    authority = resolve_request_authority(connection, cfg)
    if authority is None:
        raise PermissionDenied("Invalid or untrusted request host/origin authority")

    if cfg.deployment_profile == "vps":
        if not authority.is_https:
            raise PermissionDenied("HTTPS is required for browser authentication in VPS profile")
        if (
            authority.configured_panel_origin is not None
            and not authority.configured_panel_origin.startswith("https://")
        ):
            raise PermissionDenied("Configured VPS panel origin must use HTTPS")
        return authority

    # Plain HTTP browser sessions are confined to the direct loopback listener.
    if authority.is_https:
        return authority

    bind_port = _get_verified_bind_port()
    effective_port = authority.port if authority.port is not None else 80
    if (
        authority.is_loopback_host
        and not authority.has_proxy_headers
        and effective_port == bind_port
    ):
        return authority

    raise PermissionDenied("Untrusted local browser authority")


def validate_browser_mutation_csrf(
    connection: HTTPConnection,
    settings: AppSettings | None = None,
) -> RequestAuthority:
    """Enforce exact Origin + X-ONX-Intent: 1 for browser state-changing requests."""
    authority = require_valid_browser_authority(connection, settings)

    if not has_valid_intent_header(connection):
        raise PermissionDenied("Missing or invalid X-ONX-Intent header")

    origin_values = _get_header_values(connection, "origin")
    if len(origin_values) != 1:
        raise PermissionDenied("Missing or duplicate Origin header")
    parsed_origin = parse_origin_header(origin_values[0])
    if parsed_origin is None or parsed_origin != authority.canonical_origin:
        raise PermissionDenied("Origin does not match canonical panel authority")

    return authority


def validate_browser_cookie_request(
    connection: HTTPConnection,
    settings: AppSettings | None = None,
) -> RequestAuthority:
    """Validate authority and CSRF requirements for cookie-authenticated HTTP requests."""
    method = str(connection.scope.get("method", "GET")).upper()
    if method not in SAFE_HTTP_METHODS:
        return validate_browser_mutation_csrf(connection, settings)

    authority = require_valid_browser_authority(connection, settings)
    origin_values = _get_header_values(connection, "origin")
    if len(origin_values) > 1:
        raise PermissionDenied("Duplicate Origin header")
    if len(origin_values) == 1:
        parsed_origin = parse_origin_header(origin_values[0])
        if parsed_origin is None or parsed_origin != authority.canonical_origin:
            raise PermissionDenied("Origin does not match canonical panel authority")
    return authority


def validate_local_ambient_request(
    connection: HTTPConnection | None = None,
    settings: AppSettings | None = None,
    *,
    client_host: str | None = None,
    headers: Mapping[str, str] | None = None,
    method: str | None = None,
    scheme: str | None = None,
    native_capability: bool = False,
) -> RequestAuthority | None:
    """Strict fail-closed validation for ambient local zero-login browser requests.

    Enforces:
      - ``deployment_profile == "local"`` and loopback bind
      - loopback client peer IP
      - zero ``X-Forwarded-*`` / known proxy headers
      - sole ``Host`` header targeting loopback on the verified actual bind port
      - canonical ``http`` scheme only
      - ``X-ONX-Intent: 1`` header
      - safe reads: ``Sec-Fetch-Site: same-origin`` (and no mismatched Origin)
      - mutations: exact ``Origin`` matching canonical loopback origin (including port)

    When ``native_capability=True`` (caller already verified a host-private local
    capability), absent ``Origin`` / ``Sec-Fetch-Site`` headers are permitted for
    native local clients, while any present or duplicate ``Origin`` /
    ``Sec-Fetch-Site`` header and all host/port/scheme/proxy/intent checks remain
    strictly enforced.
    """
    from app.core.config import ConfigFactory
    from app.core.local_auth import is_local_profile_and_loopback_bound, is_loopback_client_ip

    cfg = settings or ConfigFactory.global_settings()
    if not is_local_profile_and_loopback_bound(cfg):
        return None

    if connection is not None:
        peer = connection.client.host if connection.client else None
        header_source: HTTPConnection | Mapping[str, str] = connection
        eff_method = str(connection.scope.get("method", "")).upper()
        eff_scheme = _normalize_scheme(connection.url.scheme)
    else:
        peer = client_host
        if headers is None or not method or not scheme:
            return None
        header_source = headers
        eff_method = method.strip().upper()
        eff_scheme = _normalize_scheme(scheme)

    if not eff_method or eff_scheme != "http":
        return None
    if not is_loopback_client_ip(peer):
        return None
    if has_any_proxy_headers(header_source):
        return None

    sole_host = parse_sole_host(header_source)
    if sole_host is None:
        return None
    host, port = sole_host
    if not _is_loopback_host(host):
        return None

    bind_port = _get_verified_bind_port()
    effective_port = port if port is not None else 80
    if effective_port != bind_port:
        return None

    canonical_origin = _format_origin("http", host, effective_port)

    if not has_valid_intent_header(header_source):
        return None

    origin_values = _get_header_values(header_source, "origin")
    if len(origin_values) > 1:
        return None

    sfs_values = _get_header_values(header_source, "sec-fetch-site")
    if len(sfs_values) > 1:
        return None
    sfs = sfs_values[0].strip().lower() if len(sfs_values) == 1 else ""

    if len(origin_values) == 1:
        parsed_origin = parse_origin_header(origin_values[0])
        if parsed_origin is None or parsed_origin != canonical_origin:
            return None

    if len(sfs_values) == 1 and sfs != "same-origin":
        return None

    if eff_method in SAFE_HTTP_METHODS:
        if not sfs_values and not native_capability:
            return None
    elif not origin_values and (sfs_values or not native_capability):
        return None

    return RequestAuthority(
        effective_scheme="http",
        host=host,
        port=effective_port,
        canonical_origin=canonical_origin,
        is_https=False,
        is_loopback_host=True,
        is_trusted_proxy=False,
        has_proxy_headers=False,
        configured_panel_origin=None,
    )


def resolve_cors_origins(settings: AppSettings) -> tuple[list[str], bool]:
    """Return ``(allow_origins, allow_credentials)`` with zero wildcard credentialed CORS."""
    origins: list[str] = []
    seen: set[str] = set()

    raw_panel = (getattr(settings, "panel_origin", "") or "").strip()
    if raw_panel:
        try:
            canon = validate_canonical_origin(raw_panel)
            if canon not in seen:
                seen.add(canon)
                origins.append(canon)
        except ValueError:
            pass

    for item in getattr(settings, "cors_origins", ()) or ():
        if not isinstance(item, str):
            continue
        cleaned = item.strip()
        if not cleaned or "*" in cleaned:
            continue
        try:
            canon = validate_canonical_origin(cleaned)
        except ValueError:
            continue
        if canon not in seen:
            seen.add(canon)
            origins.append(canon)

    if origins:
        return origins, True
    return [], False


def set_auth_cookies(
    response: Response,
    *,
    access_token: str,
    refresh_token: str,
    remember_me: bool,
    access_max_age: int = 900,
    refresh_max_age: int | None = None,
) -> None:
    """Attach host-only ``Secure; HttpOnly; SameSite=Lax`` browser session cookies."""
    from app.modules.auth.infrastructure.jwt import ACCESS_TOKEN_TTL
    from app.modules.auth.infrastructure.sessions import REMEMBER_ABSOLUTE_TTL

    bounded_access_age: int | None = None
    bounded_refresh_age: int | None = None
    if remember_me:
        bounded_access_age = max(1, min(int(access_max_age), ACCESS_TOKEN_TTL))
        max_abs = int(REMEMBER_ABSOLUTE_TTL.total_seconds())
        raw_refresh_age = max_abs if refresh_max_age is None else int(refresh_max_age)
        bounded_refresh_age = max(1, min(raw_refresh_age, max_abs))

    response.set_cookie(
        key=ACCESS_COOKIE_NAME,
        value=access_token,
        max_age=bounded_access_age,
        path=ACCESS_COOKIE_PATH,
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.set_cookie(
        key=REFRESH_COOKIE_NAME,
        value=refresh_token,
        max_age=bounded_refresh_age,
        path=REFRESH_COOKIE_PATH,
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def clear_auth_cookies(response: Response) -> None:
    """Expire both browser session cookies with matching paths and attributes."""
    response.delete_cookie(
        key=ACCESS_COOKIE_NAME,
        path=ACCESS_COOKIE_PATH,
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )
    response.delete_cookie(
        key=REFRESH_COOKIE_NAME,
        path=REFRESH_COOKIE_PATH,
        domain=None,
        secure=True,
        httponly=True,
        samesite="lax",
    )


def apply_no_store_headers(response: Response) -> None:
    """Force non-cacheable auth/API responses, including errors."""
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
