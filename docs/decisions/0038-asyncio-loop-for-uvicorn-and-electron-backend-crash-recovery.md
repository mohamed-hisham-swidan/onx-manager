# ADR-0038: `uvicorn --loop asyncio`, Electron Backend Crash Recovery & Playit Disable Hygiene

**Status**: Accepted (Implemented)  
**Date**: 2026-12-02  
**Author**: Project Owner  

## Context (v0.1.0 Forensic Findings)

Live Electron testing on Linux (`systemd 262.2-1`, `glibc 2.44`, `Python 3.12.14`, `uvloop 0.23.0`) uncovered a P0 crash during Playit.gg exposure re-enable (`Disable Exposure` → `Save & Apply playit.gg Exposure`), documented in [2026-12-02 Forensic Finding](../findings/2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md):

1. **`uvloop` `libuv-worker` `SIGABRT` on DNS Resolution (`libnss_resolve.so.2`)**:
   - `desktop/src/backendManager.js`, `launcher.py`, `backend/Dockerfile`, and `install.sh` launched `uvicorn` without an explicit `--loop` flag, causing `uvicorn[standard]` to default to `uvloop`.
   - When `SetServerExposureHandler` ran `PlayitApiClient.get_rundata()` via `aiohttp`, `uvloop`'s `uv__getaddrinfo_work` worker thread invoked glibc `getaddrinfo()` → `libnss_resolve.so.2` (`_nss_resolve_gethostbyname4_r`) → **`SIGABRT` (signal 6)**, aborting the entire backend process mid-request.
2. **Silent Signal-Exit Swallowing & Dead-Origin Lockup in Electron**:
   - In `desktop/src/backendManager.js`, the `child.once("exit", (code, signal) => ...)` handler checked `code ? ... : null`; for signal terminations (`code === null, signal === "SIGABRT"`), the error was silently dropped as `null` and status was set to `"stopped"`.
   - `desktop/src/main.js` did not recover `mainWindow` back to `launcher.html` on unexpected local backend crashes or `did-fail-load` on the local backend origin, leaving the desktop app collapsed on a dead `127.0.0.1:<port>`.
3. **Missing Root Frontend `<ErrorBoundary>`**:
   - `<ErrorBoundary>` only wrapped `<Outlet />` inside `AppShell` and `ServerShell`, leaving root providers, `WebSocketManager`, and route guards unprotected against unrecoverable white screens.
4. **Stale `playit_tunnel_id` & Orphaned Server Exposure Rows**:
   - `ServerExposureTarget.mark_disabled()` (`backend/app/modules/exposure/domain/aggregate.py`) did not clear `self._playit_tunnel_id` after `DisableServerExposureHandler` deleted the remote Playit tunnel.
   - `compute_desired_agent_running()` (`backend/app/modules/exposure/application/commands.py`) counted `server_exposure` rows without verifying that the owning server still exists in `servers`, allowing orphaned rows from deleted servers to keep `playitd` running indefinitely.

## Decision

1. **Force `--loop asyncio` Across All `uvicorn` Entrypoints**:
   - Pass `--loop asyncio` in `desktop/src/backendManager.js`, `launcher.py`, `backend/Dockerfile`, and `install.sh` so outbound async DNS resolution uses Python's standard `ThreadPoolExecutor` rather than `libuv`'s `uv__getaddrinfo_work` thread pool, eliminating the `libnss_resolve.so.2` `SIGABRT` crash on modern Linux (`systemd 262+`) while remaining fully portable across Linux, macOS, and Windows.
2. **Explicit Signal-Crash Detection & Automatic Launcher Recovery in Electron**:
   - In `desktop/src/backendManager.js`, treat any unexpected child exit while running (`!this._aborted && (code !== 0 || Boolean(signal))`) as `status: "error"` with a human-readable message (`Backend exited unexpectedly (signal SIGABRT)` / `(code <n>)`) while preserving recent stdout/stderr logs.
   - In `desktop/src/main.js`, listen for unexpected local backend `status === "error"` transitions and main-frame `did-fail-load` events on the local origin (excluding `ERR_ABORTED` `-3`) and safely navigate `mainWindow` back to `launcher.html` (with a re-entry guard against navigation loops) so the user sees the crash reason, logs, and a working one-click **Restart Local Backend** button.
3. **Root Frontend `<ErrorBoundary>`**:
   - Wrap `<App />` with `<ErrorBoundary>` in `frontend/src/main.tsx` so errors in guards, `WebSocketManager`, or shell headers render a token-compliant recovery view instead of a blank screen.
4. **Playit Disable Hygiene & Orphan Filtering**:
   - Clear `self._playit_tunnel_id = None` inside `ServerExposureTarget.mark_disabled()`.
   - Filter `compute_desired_agent_running()` against existing `ServerModel.id` rows so deleted-server orphan rows never keep `host_playit_agent.desired_agent_running` stuck at `True`.

## Consequences

- **Positive**:
  - Eliminates the `SIGABRT` crash in `uvicorn`/`aiohttp` DNS resolution on Linux with `systemd-resolved` (`systemd 262+`).
  - Any future unexpected local backend exit or signal crash in Electron recovers cleanly to `launcher.html` with diagnostics and one-click restart instead of collapsing the UI.
  - Playit disable → re-enable leaves zero stale tunnel IDs, and `playitd` stops cleanly when no live server or panel exposure requires it.
  - Zero new HTTP routes (`219/219` route contract unchanged) and zero database migrations (`b1e2100000035` unchanged).
- **Trade-off**:
  - Using `--loop asyncio` instead of `uvloop` trades a minor micro-benchmark event-loop overhead (imperceptible for a single-worker control plane) for deterministic C/NSS stability across modern Linux distributions.

## Verified References

- [Forensic Finding: 2026-12-02 Playit `uvloop` `SIGABRT` & Electron Recovery](../findings/2026-12-02-playit-uvloop-sigabrt-and-electron-recovery.md)
- `desktop/src/backendManager.js`, `desktop/src/main.js`, `desktop/src/launcher.js`
- `launcher.py`, `backend/Dockerfile`, `install.sh`
- `backend/app/modules/exposure/domain/aggregate.py` (`ServerExposureTarget.mark_disabled`)
- `backend/app/modules/exposure/application/commands.py` (`compute_desired_agent_running`)
- `frontend/src/main.tsx`
- `desktop/src/test/backendManager.test.mjs`, `desktop/src/test/securityAndLifecycle.test.mjs`
- `backend/tests/exposure/test_playit.py`
- Amends [ADR-0035](0035-electron-desktop-ipc-origin-lock-and-supervision.md)
