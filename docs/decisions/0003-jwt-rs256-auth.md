# ADR-0003: RS256 Authentication and Audit Integrity

**Status:** Accepted
**Date:** 2026-07-22
**Author:** ONX Manager Maintainers

## Context

The panel needs credentials it can revoke and an audit history that reveals tampering.

## Decision

- Sign access tokens with RS256. Load a configured private key or generate and persist one on first startup so restarts do not invalidate otherwise valid tokens.
- Issue opaque refresh tokens, store only their hashes, and rotate them on use. Link audit entries with a SHA-256 hash chain.

## Consequences

- Access tokens can be verified without sharing the signing key.
- Refresh and logout require a database lookup. The audit chain detects tampering; it does not prevent it.

## Related

[ADR-0012: Role-Based HTTP and WebSocket Authorization](0012-rbac-v2-and-http-ws-authorization.md).

The current browser uses bearer access tokens and rotating refresh tokens; it does not have revocable session families. [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md) records the scheduled browser cutover. The audit chain is not an independent integrity anchor; see the scheduled amendment in ADR-0012.
