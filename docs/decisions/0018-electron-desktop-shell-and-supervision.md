# ADR-0018: Electron Shell and Local Backend Supervision

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

Desktop users should be able to run a local backend or connect to a remote panel without maintaining a second UI or giving the remote page native privileges.

## Decision

- Load the shared web app in Electron. Restrict privileged IPC to the bundled launcher and check the origin of navigation. Supervise the local backend, keep it running in the background across window close and Remote VPS switches, and tear down its process tree on explicit stop (**Stop Panel**) or full shutdown (**Stop Local Panel and Quit**).
- Use `uvicorn --loop asyncio` in bundled launch paths. Return to the launcher with logs and a restart action after a nonzero or signalled backend crash. Treat a clean exit with code `0` as stopped.
- Electron **45.6.1** separates the privileged launcher from the sandboxed panel. The windows and preloads are distinct; the launcher uses an in-memory partition and Local Panel and each saved remote profile use separate persistent partitions.

## Consequences

- Only the launcher can invoke privileged IPC. Panel browser cookies are isolated by profile; there is no native `safeStorage` grant.
- The shell can recover from a local backend failure without reloading an unavailable panel origin.

## Related

[Desktop backend crash incident](../findings/2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md).

## Connection Lifecycle

One current intent coordinates start, stop, connect and switch. Intentional Stop during DB reconciliation ends as stopped. Commit a remote connection only after canonical HTTPS validation and panel load, with normal certificate trust. **Switch Connection** leaves the Local Panel running in the background; operators shut it down explicitly via **Stop Panel** or tray **Stop Local Panel and Quit** without stopping running Minecraft servers. The copied Linux Local install command includes `--mode=local`.

See [ADR-0022](0022-cookie-sessions-csrf-and-ws-tickets.md) and [ADR-0023](0023-https-ingress-private-api-and-async-operations.md).
