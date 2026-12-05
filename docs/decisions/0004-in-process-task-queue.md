# ADR-0004: In-Process Background Jobs

**Status:** Accepted
**Date:** 2026-07-23
**Author:** ONX Manager Maintainers

## Context

Scheduled work must run on a single host without requiring a separate broker or worker deployment.

## Decision

- Run APScheduler and the in-process task queue in the backend. Do not require Redis or Arq.
- At startup, reclaim pending jobs and mark stale running jobs failed. Keep exhausted event deliveries in a separate, bounded in-memory failure queue.

## Consequences

- A single backend is enough to schedule and run jobs.
- Restart recovery does not resume interrupted work mid-execution. The in-memory event failure queue does not survive a restart.
