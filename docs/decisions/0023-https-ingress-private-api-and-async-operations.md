# ADR-0023: HTTPS Ingress, Private API, and Async Operations

**Status:** Accepted
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Context

The panel needs one trusted ingress and a runtime contract that does not make game continuity depend on the panel process. An operation row cannot substitute for a filesystem recovery journal.

## Decision

- Remove default backend host publishing in both Compose topologies; keep service-network access, provider egress and container health checks. Allow an explicit `127.0.0.1:8000` diagnostic override, not shared plaintext ingress. Use one canonical HTTPS origin and one supported Nginx configuration for native and Compose installs. A native service stays on loopback; an outer TLS proxy sets `X-Forwarded-Proto https` directly to the backend (or terminates TLS on the edge container itself) rather than routing through the plaintext HTTP Nginx listener. Trust forwarded scheme and authority only from the configured edge, which replaces incoming forwarding headers. Support trusted private CAs and SSH tunneling for private access; no certificate bypass or subpath deployment support.
- Preserve games when the panel stops and reattach verified owned runtimes on restart. Owner-only **Safe Drain / Stop All** holds lifecycle leases for confirmed main runtimes and reports save/exit evidence per target. It is not a global shutdown latch. REST status owns asynchronous operation outcomes; cancellation is a request until settled. Admission accounts for peak disk per device and effective memory limits with headroom. Retry only under the workload's replay or reconciliation policy.
- Panel and game exposure are separate authority and networking layers. Panel Exposure requires credentials; managed game routes can be configured without a Local Panel password. Disabling a game route leaves Docker binds intact. Diagnostic reads do not reconcile state.
- The [native update foundation](../DEPLOYMENT.md#upgrading) uses separate authenticated preview and host apply, staged health verification, and rollback that refuses to discard later changes. First supported baseline is `v0.1.1` after platform acceptance, not the historical `v0.1.0` tag.

## Consequences

HTTPS ingress enables cookie sessions and exact-Origin tickets ([ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md)). Runtime reattachment and leases build on journal recovery and the recovery proofs in [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md); scheduled jobs remain a separate execution contract ([ADR-0004](0004-in-process-task-queue.md)).
