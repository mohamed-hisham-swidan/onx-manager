# ADR-0012: Role-Based HTTP and WebSocket Authorization

**Status:** Accepted
**Date:** 2026-11-26
**Author:** ONX Manager Maintainers

## Context

Instance owners need to delegate administration without granting every operator full access to every server.

## Decision

- Use four roles: `owner`, `admin`, `server_admin`, and `viewer`. Scope access to assigned servers unless all-server access is granted. Apply explicit per-user denies and let one invitation assign several servers.
- Use the same permission model for HTTP and WebSocket subscriptions, including `server:read`. Check the live route contract against all 219 entries: 218 HTTP and one WebSocket. Mark intentionally public routes explicitly.

## Consequences

- Operators can delegate limited access without creating custom roles.
- New or changed routes must update the contract. Coverage is not a claim that every route requires authentication.
