# ADR-0018: Electron Shell and Local Backend Supervision

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

Desktop users should be able to run a local backend or connect to a remote panel without maintaining a second UI or giving the remote page native privileges.

## Decision

- Load the shared web app in Electron. Restrict privileged IPC to the bundled launcher and check the origin of navigation. Supervise the local backend and tear down its process tree on stop, quit, or switch to a remote panel.
- Use `uvicorn --loop asyncio` in bundled launch paths. Return to the launcher with logs and a restart action after a nonzero or signalled backend crash. Treat a clean exit with code `0` as stopped.
- Support optional local auto-start and explicit Stop from the launcher. The current launcher and panel share a window; IPC sender checks are not renderer partition isolation.

## Consequences

- Privileged IPC invokes have launcher sender checks; the shared preload and profile are not a separate privilege boundary.
- The shell can recover from a local backend failure without reloading an unavailable panel origin.

## Related

[Desktop backend crash incident](../findings/2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md).

## Planned v0.1.1 Amendment (Waves 0 and 1)

- Separate the privileged bundled launcher into its own window, preload and partition. Give the sandboxed panel no privileged preload; isolate panel storage by connection profile. Use panel browser cookies, not an implicit native grant or a separate saved password.
- **Wave 0:** An intentional Stop during DB reconciliation must end as `stopped`, not a launcher failure.
- **Wave 1:** Coordinate start, stop, connect and switch through one current intent. Prevent stale completions from changing the profile. Commit a remote profile only after successful canonical HTTPS origin validation and load. Offer visible **Switch Connection** and disclose when switching stops the local panel process. The Linux Local Panel install command must explicitly select `--mode=local`. Replace Electron 35.7.5 with a supported major; use trusted public or private CAs without bypassing certificate checks. Native `safeStorage` grants are deferred.

See [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md) and [ADR-0023](0023-https-ingress-private-api-and-async-operations.md).
