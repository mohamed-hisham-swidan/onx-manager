# ADR-0018: Electron Shell and Local Backend Supervision

**Status:** Accepted
**Date:** 2026-11-23
**Author:** ONX Manager Maintainers

## Context

Desktop users should be able to run a local backend or connect to a remote panel without maintaining a second UI or giving the remote page native privileges.

## Decision

- Load the shared web app in Electron. Restrict privileged IPC to the bundled launcher and check the origin of navigation. Supervise the local backend and tear down its process tree on stop, quit, or switch to a remote panel.
- Use `uvicorn --loop asyncio` in bundled launch paths. Return to the launcher with logs and a restart action after a nonzero or signalled backend crash. Treat a clean exit with code `0` as stopped.

## Consequences

- A remote panel cannot use privileged desktop IPC.
- The shell can recover from a local backend failure without reloading an unavailable panel origin.

## Related

[Desktop backend crash incident](../findings/2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md).
