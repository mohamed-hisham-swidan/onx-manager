# ADR-0013: Local Zero-Login and Exposure Gating

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

A panel used only from the same machine should not require a password, but a later network exposure must not inherit passwordless access.

## Decision

- Preserve automatic Local Owner on loopback by default. Require strict Host, direct loopback peer and bind, and no proxy headers. Browser mutations require exact Origin and intent proof; native callers can present a host-private capability. Capability enforcement can be required on loopback. Credential and exposure changes invalidate affected Local sockets. Use the configured canonical panel origin for invites.
- **Panel Exposure** and non-loopback panel access require a password. Authorized **Server Exposure** does not require a panel password; warn if `online-mode=false` or no whitelist is enabled. **Off** turns off the managed provider route, not Docker binds. Diagnostic reads observe without reconciling.
- See [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md) for ticket admission and [ADR-0023](0023-https-ingress-private-api-and-async-operations.md) for the separate ingress layers.

## Related

[Console and WebSocket incident](../findings/2026-12-02-console-rcon-churn-and-local-ws-auth.md).
