# ADR-0009: Docker-Only Server Runtime and Hardening

**Status:** Accepted
**Date:** 2026-11-20
**Author:** ONX Manager Maintainers

## Context

Running Minecraft directly on the host produces different isolation and resource limits across platforms.

## Decision

- Run managed Minecraft servers only in Docker. Apply the same hardening baseline to server, installer, and isolated workloads: non-root execution, dropped capabilities, no privilege escalation, bounded process counts, and validated data mounts.
- Admit workloads against the host’s RAM and CPU budget. Bind isolated versioned runtimes to immutable revisions, not moving branch heads. Verify ownership before residual host-process cleanup.
- Provision asynchronously with bounded download progress; installer output that is not a terminal outcome is not failure evidence. Separate provisioning, a running container and Minecraft readiness; evaluate readiness against the current Docker `StartedAt` epoch.

## Consequences

- Docker Engine or Docker Desktop is required to run servers.
- Legacy cleanup does not make direct host execution a supported runtime.
- Legacy cleanup remains ownership-scoped. Durable headroom accounting and Safe Drain are scheduled in [ADR-0023](0023-https-ingress-private-api-and-async-operations.md); an inspect error is not positive absence under [ADR-0021](0021-transactional-recovery-and-fail-closed-liveness.md).
