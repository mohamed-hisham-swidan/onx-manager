# Finding: Console RCON Open/Close Churn & Local Zero-Login WebSocket `• POLLING`

**Date:** 2026-12-02  
**Release:** `v0.1.0`  
**Severity:** P0 (Launch Blocker)  
**Linked Decision:** [ADR-0037](../decisions/0037-persistent-console-rcon-and-local-ws-auth-context.md)

---

## 1. Incident Summary

During live testing on a running Purpur Docker container in loopback `local` zero-login mode:
1. Console commands suffered ~8-second stalls and spammed Minecraft logs with `Thread RCON Client /172.17.0.1 started` / `shutting down` on every single command.
2. The console header displayed the degraded yellow **`• POLLING`** badge instead of green **`• LIVE`**, triggering 3-second HTTP `GET /console` (`docker logs --tail 200`) polling contention.

---

## 2. Root Cause Chain

1. **Per-Command RCON Churn (`backend/app/modules/server/infrastructure/providers/docker.py` & `backend/app/api/v1/routers/servers.py`):**
   - `DockerProvider.execute_command()` created a fresh one-shot `AsyncRCONClient` per command, authenticated, executed one command, and closed the TCP socket in `finally:`, incurring full TCP + RCON auth + Minecraft RCON thread-spawn overhead every time.
   - `_SendConsoleCommandImpl.handle()` kept its SQLAlchemy `AsyncSession` open while awaiting `provider.execute_command(handle, command)`.
2. **Missing `live_ctx` on Local Zero-Login WebSocket (`backend/app/websocket/endpoint.py`):**
   - When `token == ""` on a verified loopback connection, `websocket_endpoint()` resolved `local_claims` via `resolve_local_auto_auth()` but left `live_ctx = None` and skipped `_authorizer.set_user_context(user_id, live_ctx)`.
   - Once `ensure_local_admin_provisioned()` created `local-admin` in `onx.db`, `WSConnectionHandler._can_subscribe_resource_from_db()` rejected `server:*`, `server:<id>:console`, and `metrics:<id>` with `PERMISSION_DENIED`, forcing the frontend `WSClient` into `DEGRADED` (`• POLLING`) mode.

---

## 3. Fixes Implemented & Verification

- Reused per-server `PersistentRCONClient` instances in `DockerProvider._rcon_clients` with credential-change invalidation and deterministic teardown on `start()` / `stop()` / `destroy()` / `_evict_rcon_state()`.
- Released the SQLAlchemy `AsyncSession` in `_SendConsoleCommandImpl.handle()` before executing RCON network I/O.
- Populated `live_ctx` via `load_user_model_with_roles()` + `load_user_auth_context()` (with a verified loopback fallback) in `websocket_endpoint()` before `handler.handle(...)`, while preserving fail-closed `WS_1008_POLICY_VIOLATION` rejection for non-loopback or spoofed connections.
- Verified with `backend/tests/servers/test_console_rcon.py` and `backend/tests/realtime/test_websocket.py` (commit `e672bba`).
