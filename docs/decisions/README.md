# Architecture Decision Records

These records explain enduring choices in ONX Manager: the problem, the decision, and its consequences.

Decision status describes this checkout. Implementation does not constitute owner sign-off or a tagged release; see the [release roadmap](../roadmap/v0.1.1.md).

| ID | Title | Date | Status |
|---|---|---|---|
| 0001 | [Modular Monolith with Hexagonal Boundaries](0001-modular-monolith.md) | 2026-07-22 | Accepted |
| 0002 | [Separate Command, Query, and Event Buses](0002-command-query-event-buses.md) | 2026-07-22 | Accepted |
| 0003 | [RS256 Authentication and Audit Integrity](0003-jwt-rs256-auth.md) | 2026-07-22 | Accepted |
| 0004 | [In-Process Background Jobs](0004-in-process-task-queue.md) | 2026-07-23 | Accepted |
| 0005 | [Shared Commit Graph and Safe Branch Updates](0005-shared-commit-dag-and-branch-cas.md) | 2026-09-17 | Accepted |
| 0006 | [Ownership-Aware Backend Port Selection](0006-dynamic-backend-port.md) | 2026-10-20 | Accepted |
| 0007 | [Semantic Design Tokens and Shared Shells](0007-design-token-system-and-shells.md) | 2026-11-04 | Accepted |
| 0008 | [GNU AGPL-3.0-only License](0008-agpl-3-0-only-license.md) | 2026-11-30 | Accepted |
| 0009 | [Docker-Only Server Runtime and Hardening](0009-docker-only-runtime-and-hardening.md) | 2026-11-20 | Accepted |
| 0010 | [Simple and Advanced Server Modes](0010-simple-vs-advanced-mode.md) | 2026-11-20 | Accepted |
| 0011 | [Host-State Isolation and Journaled Refresh](0011-host-state-isolation-and-journaled-swap.md) | 2026-11-18 | Accepted |
| 0012 | [Role-Based HTTP and WebSocket Authorization](0012-rbac-v2-and-http-ws-authorization.md) | 2026-11-26 | Accepted |
| 0013 | [Local Zero-Login and Exposure Gating](0013-local-zero-login-and-exposure-gate.md) | 2026-11-23 | Accepted |
| 0014 | [Content-Addressed Modpack Replacement](0014-modpack-cas-and-clean-replacement.md) | 2026-12-02 | Accepted |
| 0015 | [Upgrade Health Checks and Portable Sandboxes](0015-upgrade-health-gate-and-portable-sandboxes.md) | 2026-11-26 | Accepted |
| 0016 | [Capability-Gated Marketplace](0016-capability-gated-marketplace.md) | 2026-12-01 | Accepted |
| 0017 | [Two-Tier Backups and Safe Restore](0017-two-tier-encrypted-backups.md) | 2026-11-21 | Accepted |
| 0018 | [Electron Shell and Local Backend Supervision](0018-electron-desktop-shell-and-supervision.md) | 2026-11-23 | Accepted |
| 0019 | [Portable Installer Runtimes](0019-portable-installer-runtimes.md) | 2026-11-30 | Accepted |
| 0020 | [Opt-in World Rehearsal and Chunk Error Scanning](0020-opt-in-world-rehearsal-and-chunk-error-scanning.md) | 2026-12-07 | Accepted |
| 0021 | [Transactional Recovery and Fail-Closed Liveness](0021-transactional-recovery-and-fail-closed-liveness.md) | 2026-12-07 | Accepted — Implemented; release acceptance pending |
| 0022 | [Cookie Sessions, CSRF, and WebSocket Tickets](0022-cookie-sessions-csrf-and-ws-tickets.md) | 2026-12-07 | Accepted — Implemented; release acceptance pending |
| 0023 | [HTTPS Ingress, Private API, and Async Operations](0023-https-ingress-private-api-and-async-operations.md) | 2026-12-07 | Accepted — Implemented; release acceptance pending |
