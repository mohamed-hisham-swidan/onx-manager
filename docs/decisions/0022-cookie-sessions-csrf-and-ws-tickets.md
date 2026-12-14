# ADR-0022: Cookie Sessions, CSRF, and WebSocket Tickets

**Status:** Accepted — Implemented; release acceptance pending
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Context

Browser-readable bearer credentials and reusable WebSocket URL credentials do not provide revocable browser session authority.

## Decision

- **D13:** Use a host-only `HttpOnly`, `Secure`, `SameSite=Lax` cookie. Default to browser-session persistence; **Remember Me** is explicit opt-in. Enforce server-side idle and absolute limits; polls, heartbeats and reconnects do not count as activity. Atomically rotate session credentials in the database, detect replay, and revoke the family on confirmed reuse. Coordinate rotation and sign-out across tabs without exposing credentials to JavaScript. Require CSRF proof and an exact allowed Origin on cookie-authenticated mutations. Logout and account deactivation revoke affected sessions and close their sockets; reactivation never restores them. Cut over with a one-time sign-in and discard old browser tokens; do not convert them into sessions.
- **D15:** The single backend worker issues opaque, one-use WebSocket tickets with a 30-second TTL to an authorized session. Require exact Origin and atomically consume the ticket on upgrade; do not accept reusable bearer credentials in browser WebSocket URLs. Recheck authorization for subscriptions and outbound delivery; close on expiry, revocation or boundary change even for silent clients. Reconnect with a fresh ticket and recover operation state from REST, independently of console delivery.
- **D16:** Successful bootstrap creates the Owner, consumes the setup credential and sends the operator to Login with a success message. It issues no browser session; explicit login is the only next step that signs the operator in.
- Machine callers remain separate: `Authorization: Bearer onx_…` presents a scoped API key, not a browser JWT. Ticket minting requires current browser or eligible Local Owner authority, not an API key.

## Consequences

Browser sessions depend on the canonical HTTPS origin from [ADR-0023](0023-https-ingress-private-api-and-async-operations.md) (Wave 0). Loopback identity and native privilege remain separate boundaries under [ADR-0013](0013-local-zero-login-and-exposure-gate.md) and [ADR-0018](0018-electron-desktop-shell-and-supervision.md). Scaling beyond one worker needs shared ticket and revocation authority; WebSocket delivery is not a durable operation log (Wave 3).
