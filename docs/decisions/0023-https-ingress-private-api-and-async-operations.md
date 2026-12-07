# ADR-0023: HTTPS Ingress, Private API, and Async Operations

**Status:** Accepted — Scheduled for v0.1.1 (Wave 0)
**Date:** 2026-12-07
**Author:** ONX Manager Maintainers

## Current Baseline

Base and Docker-outside-of-Docker (DooD) Compose publish the backend directly even though the frontend already proxies the API and WebSocket on the service network. The in-process operation engine records phases, steps and timing and reconciles interrupted records on startup; that does not replay an interrupted filesystem transaction.

## Target Decision

- **D11 (Wave 0):** Remove default backend host publishing in both Compose topologies; keep service-network access, provider egress and container health checks. Allow an explicit `127.0.0.1:8000` diagnostic override, not shared plaintext ingress. Use one canonical HTTPS origin and one supported Nginx configuration for native and Compose installs. A native service stays on loopback; a host edge in front of Compose proxies a loopback-bound frontend, or a containerized edge shares the frontend network and is the sole publisher. Trust forwarded scheme and authority only from the configured edge, which replaces incoming forwarding headers. Support trusted private CAs and SSH tunneling for private access; no certificate bypass or subpath deployment support.
- **D19 (Wave 3):** Preserve games when the panel stops and reattach to verified owned runtimes on restart. Unknown daemon or runtime state fences affected operations. Offer explicit **Safe Drain / Stop All** that stops admission and confirms game exits, rather than stopping games on ordinary panel shutdown. Use asynchronous REST acceptance and authoritative status/cancellation; WebSocket reports progress, not completion authority. Reserve peak disk usage per device and cgroup memory headroom beyond JVM heap. Use durable fenced leases and an explicit replay, reconcile or fail policy per operation; cancellation is a request until execution settles.

## Consequences

HTTPS ingress enables Wave 1 cookie sessions and exact-Origin tickets ([ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md)). Wave 3 reattachment and leases build on Wave 0 journal recovery and the recovery proofs in [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md); scheduled jobs remain a separate execution contract ([ADR-0004](0004-in-process-task-queue.md)).
