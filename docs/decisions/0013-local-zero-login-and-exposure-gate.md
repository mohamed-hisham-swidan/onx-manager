# ADR-0013: Local Zero-Login and Exposure Gating

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

A panel used only from the same machine should not require a password, but a later network exposure must not inherit passwordless access.

## Current Baseline

- The `local` profile attempts passwordless identity on loopback and rejects known forwarding headers and foreign Hosts, but accepts an absent Host header. It does not require exact browser Origin or intent. The current password gate covers both panel and server exposure actions, as well as non-loopback panel binding (`403 PASSWORD_REQUIRED_FOR_EXPOSURE`).
- Apply the same local identity check to HTTP and WebSocket connections. For a verified local identity, load the normal authorization context when available. If it cannot be loaded, derive the active local administrator context with all-server access from the verified claims. Without verified claims, reject the passwordless connection.

## Planned v0.1.1 Amendment (Waves 1 and 3)

- **Wave 1 (D12):** Preserve automatic Local Owner on loopback by default. Require strict parsed Host, loopback peer and bind, no forwarding headers, exact browser Origin and same-origin intent proof. A missing, opaque or foreign Origin does not itself prove intent. An opt-in Settings toggle requires a launcher/CLI capability even on loopback. Close existing local sockets on credential or exposure boundary changes. Use the configured canonical panel origin for invites, never the incoming Host. See [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md) and [ADR-0023](0023-https-ingress-private-api-and-async-operations.md).
- **Wave 3 (D20):** Require a password for **Panel Exposure**, including non-loopback panel access. Allow **Server Exposure** without a panel password, and warn if `online-mode=false` or there is no whitelist. **Off** disables managed provider/tunnel exposure only; disclose that existing Docker port bindings remain. Diagnostic GETs are observational and do not reconcile runtime state.

## Related

[Console and WebSocket incident](../findings/2026-12-02-console-rcon-churn-and-local-ws-auth.md).
