# ADR-0012: Role-Based HTTP and WebSocket Authorization

**Status:** Accepted
**Date:** 2026-11-26
**Author:** ONX Manager Maintainers

## Context

Instance owners need to delegate administration without granting every operator full access to every server.

## Decision

- Use four roles: `owner`, `admin`, `server_admin`, and `viewer`. Scope access to assigned servers unless all-server access is granted. Instance Owner is not limited by a per-server viewer assignment. Server ownership takes precedence over a per-server viewer assignment, subject to the global viewer ceiling and explicit capability denials for non-admins.
- Apply the same permission model to HTTP and WebSocket subscriptions, including `server:read`. Distinguish public, self-service, inline and declarative authorization in the route contract. A read-only isolated test console is scoped to the authorized server and selected test identity; it does not grant a writable live console.

## Consequences

- Operators can delegate limited access without creating custom roles.
- New or changed routes must update the contract. Coverage is not a claim that every route requires authentication.

## Credential Scope and Audit Retention

- Scope invite authority and delegated grants to the acting credential, not merely its owning user; an invite can still assign several authorized servers.
- Keep API documentation and metrics off public VPS ingress, including with debug enabled. Expose diagnostics only through deliberately configured private access with appropriate authorization.
- Redact secrets in errors and logs. Audit pruning verifies the chain and retains a checkpoint for subsequent verification; it does not defend against wholesale DB rewrite.
- Machine keys use only the `onx_` prefix; reissue legacy keys. Browser sessions and socket revocation follow [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md).
