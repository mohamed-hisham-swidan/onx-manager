# ADR-0004: In-Process Background Jobs

**Status:** Accepted
**Date:** 2026-07-23
**Author:** ONX Manager Maintainers

## Context

Scheduled work must run on a single host without requiring a separate broker or worker deployment.

## Decision

- Run APScheduler and the in-process task queue in the backend. Do not require Redis or Arq.
- Own queued jobs by durable claim and lease. Reclaim only work whose policy permits redispatch; fail and reconcile interrupted effects that cannot be replayed safely. Keep exhausted event deliveries in a separate, bounded in-memory failure queue.

## Consequences

- A single backend is enough to schedule and run jobs.
- Restart recovery does not resume interrupted work mid-execution. The in-memory event failure queue does not survive a restart.

## Lifecycle Operations

The separate operation engine persists steps and terminal outcomes. It does not assume interrupted effects were undone. Lifecycle leases fence concurrent runtime mutations; use [ADR-0023](0023-https-ingress-private-api-and-async-operations.md) for runtime ownership and [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md) for filesystem recovery authority.
