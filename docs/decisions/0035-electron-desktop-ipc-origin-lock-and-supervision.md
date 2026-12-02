# ADR-0035: Thin Electron Desktop Wrapper, IPC Origin Locking & Process-Group Teardown

**Status**: Accepted (Implemented)  
**Date**: 2026-11-23  
**Author**: Project Owner  

## Context

Desktop users wanted a native app window, system tray, and one-click switching between a local host backend and a remote VPS panel without duplicating the React frontend or exposing privileged Electron IPC APIs to arbitrary remote panel URLs. In addition, stopping or quitting the desktop app on Linux/macOS/Windows needed to terminate the supervised Python backend and its child processes cleanly without leaving orphaned processes holding SQLite locks.

## Decision

Build a **thin Electron wrapper (`desktop/`)** around the standard React SPA with strict IPC origin boundaries and process-tree supervision:

1. **Zero Duplicated Frontend**: Load either the local supervised backend (`ONX_DEPLOYMENT_PROFILE=local`) or any saved remote VPS/tunnel URL directly in a single chromeless Electron window with system tray controls and a `Ctrl+Shift+K` (`Cmd+Shift+K`) connection switcher (`connectionsStore.js`).
2. **Launcher-Scoped IPC Origin Locking (`main.js`, `preload.js`)**: Restrict privileged desktop IPC handlers to the local `launcher.html` file origin (throwing `Unauthorized IPC caller: desktop bridge is restricted to the local launcher.` for remote or web origins) and verify navigation targets against the expected origin.
3. **Process-Group Teardown & Pre-Start DB Reconciliation (`backendManager.js`, `2013d88`)**: Reconcile database schema before starting the local backend; on stop/quit/switch-to-remote, tear down the entire backend process tree (`process.kill(-proc.pid, sig)` with `SIGTERM` → `SIGKILL` fallback on POSIX, and `taskkill /PID <pid> /T /F` on Windows).
4. **Native Desktop Ergonomics (`049ec62`, `4bdc04e`)**: Provide a native edit context menu (`contextMenu.js`) and automatic Electron binary self-healing (`scripts/ensure-electron.js`) for npm `allowScripts` environments.

## Consequences

- **Positive**: Remote panels loaded in the desktop shell cannot invoke privileged local Electron IPC; switching to a remote VPS stops the local backend immediately to free host RAM/CPU.
- **Trade-off**: Native desktop installers require packaging per OS (`AppImage` on Linux, NSIS `.exe` on Windows).

## Verified References

- Commits `3b7f373`, `4bdc04e`, `17225f0`, `ce93fa1`, `2013d88`, `049ec62`
- `desktop/src/main.js`, `desktop/src/backendManager.js`, `desktop/src/preload.js`, `desktop/src/contextMenu.js`, `desktop/src/connectionsStore.js`
- `desktop/src/test/securityAndLifecycle.test.mjs`, `backendManager.test.mjs`, `contextMenu.test.mjs`
- Amended by [ADR-0038](0038-asyncio-loop-for-uvicorn-and-electron-backend-crash-recovery.md) (`--loop asyncio` and automatic launcher recovery on unexpected local backend signal/crash exits)
