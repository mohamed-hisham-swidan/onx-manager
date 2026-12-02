# Finding: Playit.gg Re-Enable `uvloop` `SIGABRT` Crash & Electron Full-UI Collapse

**Date:** 2026-12-02  
**Release:** `v0.1.0`  
**Severity:** P0 (Launch Blocker)  
**Linked Decision:** [ADR-0038](../decisions/0038-asyncio-loop-for-uvicorn-and-electron-backend-crash-recovery.md)

---

## 1. Incident Summary

During a live Electron desktop session on `Survival Smp`:
1. Playit.gg public exposure was enabled and active.
2. Operator clicked **Disable Exposure**.
3. Operator immediately attempted to **re-enable Playit.gg** exposure (`Save & Apply playit.gg Exposure`).
4. **Result:** Re-enabling failed and the entire Electron UI collapsed instead of recovering or showing an isolated error.

---

## 2. Live Runtime Evidence

### A. `systemd-coredump` (`SIGABRT`, signal 6)
At `2026-12-02 14:38:37 EET` (`12:38:37 UTC`), Electron's supervised local `uvicorn` process (`PID 13749` on `127.0.0.1:8001`) aborted with `SIGABRT` inside `uvloop`'s `libuv-worker` thread:

```text
           PID: 13749 (python)
           TID: 13972 (libuv-worker)
        Signal: 6 (ABRT)
     Timestamp: Wed 2026-12-02 14:38:37 EET
  Command Line: /mnt/D/workspace/onx-manager/backend/.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8001 --workers 1

Stack trace of thread 13972:
  #0  pthread_kill (libc.so.6 + 0xaeb4b)
  #1  raise (libc.so.6 + 0x44d48)
  #2  abort (libc.so.6 + 0x257c1)
  #3  n/a (libnss_resolve.so.2 + 0x4bcb)
  ...
  #7  _nss_resolve_gethostbyname4_r (libnss_resolve.so.2 + 0x11fdc)
  #8  getaddrinfo (libc.so.6 + 0x187ef2)
  #9  uv__getaddrinfo_work (loop.cpython-312-x86_64-linux-gnu.so + 0x14fe69)
  #10 worker (loop.cpython-312-x86_64-linux-gnu.so + 0x148a65)
```

- **Host environment:** `python 3.12.14`, `uvloop 0.23.0`, `uvicorn 0.54.0`, `aiohttp 3.14.5`, `systemd 262.2-1`, `glibc 2.44`, `/etc/nsswitch.conf` (`hosts: mymachines resolve [!UNAVAIL=return] files myhostname dns`).
- **Process aftermath:** `127.0.0.1:8001` stopped listening; `playitd` (`PID 13919`) was reparented to `systemd --user` (`PID 952`).

### B. Read-Only SQLite Inspection (`onx.db?mode=ro`)
- `server_exposure` for `Survival Smp` (`5a206ead96d94c388ee4be3c246237aa`) was committed at `2026-12-02 12:38:37` with `method="playit"`, `desired_state="ENABLED"`, `aggregate_status="STARTING"`.
- `server_exposure_target` (`658efd942dc84f5691f6375f31dea7b5`) still carried the stale `playit_tunnel_id="b7c8a9e4-4b20-48f8-acad-44e912291de7"` left behind from Disable, with `status="STARTING"`, `public_address=NULL`, `error_code=NULL`.
- Four orphaned `server_exposure` rows from deleted servers remained `method="playit", desired_state="ENABLED"`, keeping `host_playit_agent.desired_agent_running = 1`.

---

## 3. Root Cause Chain

1. **Backend `SIGABRT` (`desktop/src/backendManager.js`, `backend/app/modules/exposure/application/commands.py`):**
   - `LocalBackendManager` spawned `uvicorn` without `--loop asyncio`, so `uvicorn[standard]` defaulted to `uvloop`.
   - After `SetServerExposureHandler` committed `STARTING`, its post-commit `_run_server_playit()` called `PlayitApiClient.get_rundata()` → `aiohttp` → `uvloop`'s `uv__getaddrinfo_work` on a `libuv` worker thread → `libnss_resolve.so.2` → `SIGABRT`, killing the backend mid-request before any HTTP response could be returned.
2. **Stale Tunnel ID & Orphaned Exposures (`aggregate.py`, `commands.py`):**
   - `ServerExposureTarget.mark_disabled()` cleared `public_address` and errors but left `_playit_tunnel_id` intact after `DisableServerExposureHandler` deleted the remote tunnel.
   - `compute_desired_agent_running()` counted `server_exposure` rows without filtering against live `servers` rows, keeping `playitd` running for deleted servers.
3. **Electron Full-UI Collapse (`desktop/src/backendManager.js`, `desktop/src/main.js`, `frontend/src/main.tsx`):**
   - On signal termination (`code === null, signal === "SIGABRT"`), `backendManager.js` evaluated `code ? ... : null`, silently dropping the crash error and reporting status `"stopped"` with `error = null`.
   - `main.js` did not listen for `did-fail-load` or unexpected local backend errors to fall back to `launcher.html`, leaving the window pointing at dead `127.0.0.1:8001` where `SystemStatusGuard` unmounted the entire app (or reload hit Chromium's blank `ERR_CONNECTION_REFUSED` screen).
   - Neither `frontend/src/main.tsx` nor `App.tsx` had a root `<ErrorBoundary>` protecting shell/guard/WebSocket trees.

---

## 4. Fixes Implemented & Verification

1. **Force `--loop asyncio` on all `uvicorn` entrypoints:** Updated `desktop/src/backendManager.js`, `launcher.py`, `backend/Dockerfile`, and `install.sh` to pass `--loop asyncio`.
2. **Playit Disable Hygiene & Orphan Filtering:** Cleared `self._playit_tunnel_id = None` in `ServerExposureTarget.mark_disabled()` (`backend/app/modules/exposure/domain/aggregate.py`) and filtered `compute_desired_agent_running()` against existing `ServerModel.id` rows (`backend/app/modules/exposure/application/commands.py`).
3. **Electron Signal-Crash Detection & Launcher Recovery:** Updated `desktop/src/backendManager.js` to mark unexpected non-zero/signal exits (`code !== 0 || Boolean(signal)`) as `status: "error"` with a non-null error message and preserved logs; updated `desktop/src/main.js` (`onStatusChange` + `did-fail-load` + `restartLocalBackend`) and `desktop/src/launcher.js` to return cleanly to `launcher.html` with one-click restart.
4. **Root Frontend `<ErrorBoundary>`:** Wrapped `<App />` in `<ErrorBoundary>` in `frontend/src/main.tsx`.
5. **Verification:** Passed backend exposure regression suite (`pytest tests/exposure/`), `ruff check`, desktop unit tests (`node --test src/test`) including `SIGABRT` signal-crash and `--loop asyncio` assertions, frontend `tsc --noEmit`, `npm run lint`, `vitest run src/tokens/`, `npm run build`, and all repository contract checks (`219/219` routes, DB revision `b1e2100000035`, version `0.1.0`).
