# ADR-0009: Docker-Only Server Runtime and Hardening

**Status:** Accepted
**Date:** 2026-11-20
**Author:** ONX Manager Maintainers

## Context

Running Minecraft directly on the host produces different isolation and resource limits across platforms.

## Decision

- Run managed Minecraft servers only in Docker. Apply the same hardening baseline to server, installer, and isolated workloads: non-root execution, dropped capabilities, no privilege escalation, bounded process counts, and validated data mounts.
- Admit workloads against the host’s RAM and CPU budget. Bind isolated versioned runtimes to immutable revisions, not moving branch heads. Verify ownership before residual host-process cleanup.

## Consequences

- Docker Engine or Docker Desktop is required to run servers.
- Legacy cleanup does not make direct host execution a supported runtime.
