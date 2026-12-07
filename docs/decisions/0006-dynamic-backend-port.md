# ADR-0006: Ownership-Aware Backend Port Selection

**Status:** Accepted
**Date:** 2026-10-20
**Author:** ONX Manager Maintainers

## Context

The preferred port may already be in use. The launcher must leave unrelated services alone and avoid starting a second backend against the same SQLite database.

## Decision

- Accept an explicit `--port` override ahead of environment and saved preferences. Use `8000` by default and persist the chosen port separately from the preference.
- Reuse a healthy existing ONX instance. If a foreign service occupies the preferred port, look for a free port without stopping that service. Do not launch another instance when a prior launch may still be using the database.

## Consequences

- Local tools use the active port, even when it differs from the preference.
- Startup can stop rather than risk overlapping writers. The native launcher’s port selection does not change the container’s configured port.

Desktop Local Panel auto-start is configurable and operators can stop the local process from the launcher. Port discovery does not grant a remote connection trust; see [ADR-0018](0018-electron-desktop-shell-and-supervision.md).
