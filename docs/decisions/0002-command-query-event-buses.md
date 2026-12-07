# ADR-0002: Separate Command, Query, and Event Buses

**Status:** Accepted
**Date:** 2026-07-22
**Author:** ONX Manager Maintainers

## Context

Writes, reads, and notifications have different responsibilities even when they run in one process.

## Decision

Use separate in-process buses for commands, queries, and events. Command and query calls are asynchronous and return a result to the caller. Event publication awaits subscribers.

Commands pass through idempotency, database-busy retry, and server lifecycle lease middleware. The unit of work owns transaction boundaries and publishes collected events after a successful commit.

## Consequences

- Reads and writes can evolve independently without a network boundary.
- Callers wait for event delivery. Retry handling does not turn delivery into a durable background job.

The operation engine owns long-running lifecycle progress and results; awaiting a bus message is not a substitute for an operation record. See [ADR-0023](0023-https-ingress-private-api-and-async-operations.md).
