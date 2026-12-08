"""Single-use, short-lived WebSocket upgrade ticket store and protocol helpers.

Per ADR-0022, all accepted WebSocket connections authenticate exclusively via an
opaque, single-use ticket minted by ``POST /api/v1/ws/ticket`` and presented in
``Sec-WebSocket-Protocol`` as ``["onx.v1", "ticket.<opaque>"]``.

Worker constraint:
    This store is an in-process memory map designed for ONX Manager's single-
    worker asyncio event loop. ``issue()`` and ``consume()`` are synchronous
    (no ``await`` points) so ticket lookup and single-use deletion are atomic
    within the event loop before any DB lookup or ``ws.accept()``. Multi-worker
    deployments would require a shared atomic store (e.g. Redis).
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal

from starlette.websockets import WebSocket

WS_SUBPROTOCOL = "onx.v1"
WS_TICKET_SUBPROTOCOL_PREFIX = "ticket."
TICKET_TTL_SECONDS = 30.0
TICKET_ENTROPY_BYTES = 32  # 256 bits
MAX_GLOBAL_TICKETS = 4096
MAX_TICKETS_PER_PRINCIPAL = 16

_TICKET_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,128}$")


class TicketStoreOverloadError(Exception):
    """Raised when global or per-principal pending ticket capacity is exhausted."""


@dataclass(frozen=True)
class WSTicketRecord:
    """Bound metadata stored by SHA-256 digest only (never the raw ticket)."""

    digest: str
    user_id: str
    sid: str | None
    origin: str
    authority: str
    auth_type: Literal["cookie", "local_zero_login"]
    is_local: bool
    expires_at_monotonic: float
    access_expires_at: float | None = None
    local_authority_epoch: int | None = None
    local_capability_verified: bool = False


def digest_ticket(raw_ticket: str) -> str:
    """Return the SHA-256 hex digest of a raw WebSocket ticket."""
    return hashlib.sha256(raw_ticket.encode("ascii")).hexdigest()


def parse_ws_ticket_subprotocols(ws: WebSocket) -> str | None:
    """Strictly parse ``Sec-WebSocket-Protocol`` for ``["onx.v1", "ticket.<opaque>"]``.

    Returns the raw opaque ticket string if and only if the offered subprotocol
    list contains ``onx.v1`` and exactly one well-formed ``ticket.<opaque>``
    entry with no extra or malformed subprotocols. Returns ``None`` otherwise.
    """
    raw_headers = ws.scope.get("headers") or []
    header_values = [
        v.decode("latin-1")
        for k, v in raw_headers
        if k.decode("latin-1").lower() == "sec-websocket-protocol"
    ]

    protocols: list[str] = []
    if header_values:
        for header_val in header_values:
            parts = header_val.split(",")
            for part in parts:
                cleaned = part.strip()
                if not cleaned:
                    return None
                protocols.append(cleaned)
    else:
        scope_protos = ws.scope.get("subprotocols") or []
        for proto in scope_protos:
            if not isinstance(proto, str):
                return None
            cleaned = proto.strip()
            if not cleaned:
                return None
            protocols.append(cleaned)

    if len(protocols) != 2:
        return None

    has_app_proto = False
    raw_ticket: str | None = None
    for proto in protocols:
        if proto == WS_SUBPROTOCOL:
            if has_app_proto:
                return None
            has_app_proto = True
        elif proto.startswith(WS_TICKET_SUBPROTOCOL_PREFIX):
            if raw_ticket is not None:
                return None
            candidate = proto[len(WS_TICKET_SUBPROTOCOL_PREFIX) :]
            if not _TICKET_TOKEN_RE.fullmatch(candidate):
                return None
            raw_ticket = candidate
        else:
            return None

    if not has_app_proto or raw_ticket is None:
        return None
    return raw_ticket


class WSTicketStore:
    """Bounded, monotonic-clock, digest-indexed single-use WS ticket store."""

    def __init__(
        self,
        *,
        ttl_seconds: float = TICKET_TTL_SECONDS,
        max_global: int = MAX_GLOBAL_TICKETS,
        max_per_principal: int = MAX_TICKETS_PER_PRINCIPAL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_seconds = float(ttl_seconds)
        self._max_global = int(max_global)
        self._max_per_principal = int(max_per_principal)
        self._clock = clock
        self._by_digest: dict[str, WSTicketRecord] = {}
        self._principal_digests: dict[str, set[str]] = {}

    def _remove_digest(self, digest: str) -> WSTicketRecord | None:
        record = self._by_digest.pop(digest, None)
        if record is None:
            return None
        principal_set = self._principal_digests.get(record.user_id)
        if principal_set is not None:
            principal_set.discard(digest)
            if not principal_set:
                self._principal_digests.pop(record.user_id, None)
        return record

    def _purge_expired(self, now: float) -> int:
        expired_digests = [
            digest
            for digest, rec in self._by_digest.items()
            if now >= rec.expires_at_monotonic
        ]
        for digest in expired_digests:
            self._remove_digest(digest)
        return len(expired_digests)

    def issue(
        self,
        *,
        user_id: str,
        sid: str | None,
        origin: str,
        authority: str,
        auth_type: Literal["cookie", "local_zero_login"],
        access_expires_at: float | None = None,
        local_authority_epoch: int | None = None,
        local_capability_verified: bool = False,
    ) -> str:
        """Mint a new single-use opaque ticket and index only its SHA-256 digest."""
        now = self._clock()
        self._purge_expired(now)

        if len(self._by_digest) >= self._max_global:
            raise TicketStoreOverloadError("WebSocket ticket capacity exceeded")

        principal_digests = self._principal_digests.get(user_id)
        if principal_digests is not None and len(principal_digests) >= self._max_per_principal:
            raise TicketStoreOverloadError("Too many pending WebSocket tickets")

        raw_ticket = secrets.token_urlsafe(TICKET_ENTROPY_BYTES)
        digest = digest_ticket(raw_ticket)
        record = WSTicketRecord(
            digest=digest,
            user_id=user_id,
            sid=sid,
            origin=origin,
            authority=authority,
            auth_type=auth_type,
            is_local=(auth_type == "local_zero_login"),
            expires_at_monotonic=now + self._ttl_seconds,
            access_expires_at=access_expires_at,
            local_authority_epoch=local_authority_epoch,
            local_capability_verified=local_capability_verified,
        )
        self._by_digest[digest] = record
        self._principal_digests.setdefault(user_id, set()).add(digest)
        return raw_ticket

    def consume(self, raw_ticket: str) -> WSTicketRecord | None:
        """Atomically pop and return the ticket record if valid and unexpired.

        Always removes the entry before returning so replay is impossible and
        callers cannot distinguish missing, expired, or already-consumed tickets.
        """
        if not isinstance(raw_ticket, str) or not _TICKET_TOKEN_RE.fullmatch(raw_ticket):
            return None

        now = self._clock()
        digest = digest_ticket(raw_ticket)
        record = self._remove_digest(digest)
        if record is None:
            return None
        if now >= record.expires_at_monotonic:
            return None
        return record

    def revoke_user(self, user_id: str) -> int:
        """Invalidate all pending tickets belonging to ``user_id``."""
        digests = list(self._principal_digests.get(user_id, ()))
        for digest in digests:
            self._remove_digest(digest)
        return len(digests)

    def revoke_session_ids(self, session_ids: Iterable[str]) -> int:
        """Invalidate all pending tickets bound to any session ID in ``session_ids``."""
        target_sids = {str(s).strip() for s in session_ids if s and str(s).strip()}
        if not target_sids:
            return 0
        matching = [
            digest
            for digest, rec in self._by_digest.items()
            if rec.sid is not None and rec.sid in target_sids
        ]
        for digest in matching:
            self._remove_digest(digest)
        return len(matching)

    def revoke_local(self) -> int:
        """Invalidate all pending local-authority tickets."""
        matching = [digest for digest, rec in self._by_digest.items() if rec.is_local]
        for digest in matching:
            self._remove_digest(digest)
        return len(matching)

    def clear(self) -> None:
        """Remove all pending tickets."""
        self._by_digest.clear()
        self._principal_digests.clear()

    @property
    def pending_count(self) -> int:
        return len(self._by_digest)
