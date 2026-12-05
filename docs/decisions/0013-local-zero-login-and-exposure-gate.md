# ADR-0013: Local Zero-Login and Exposure Gating

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

A panel used only from the same machine should not require a password, but a later network exposure must not inherit passwordless access.

## Decision

- Allow passwordless access only in the `local` profile on loopback. Require a loopback peer and Host header, and reject forwarding headers. Block external tunnels and non-loopback binding until credentials are configured (`403 PASSWORD_REQUIRED_FOR_EXPOSURE`).
- Apply the same local identity check to HTTP and WebSocket connections. For a verified local identity, load the normal authorization context when available. If it cannot be loaded, derive the active local administrator context with all-server access from the verified claims. Without verified claims, reject the passwordless connection.

## Consequences

- Local clients can use live updates without weakening the external access boundary.
- Operators must configure a password before exposing a passwordless local panel.

## Related

[Console and WebSocket incident](../findings/2026-12-02-console-rcon-churn-and-local-ws-auth.md).
