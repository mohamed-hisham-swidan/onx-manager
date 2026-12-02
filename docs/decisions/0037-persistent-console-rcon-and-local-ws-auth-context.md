# ADR-0037: Persistent Console RCON Reuse & Local Zero-Login WebSocket Auth Context

**Status**: Accepted (Implemented)  
**Date**: 2026-12-02  
**Author**: Project Owner  

## Context (v0.1.0 Forensic Findings)

Live testing on a running Purpur Docker container in `local` zero-login mode uncovered two P0 console/live-streaming defects:

1. **Per-Command RCON Churn & Latency (`DockerProvider.execute_command` + `_SendConsoleCommandImpl`)**:
   - `DockerProvider.execute_command()` (`backend/app/modules/server/infrastructure/providers/docker.py`) instantiated a brand-new `AsyncRCONClient` per command, authenticated, sent one command, and closed the TCP socket in `finally:`, causing Minecraft to log `Thread RCON Client /172.17.0.1 started` / `shutting down` on every command and incurring full TCP + RCON auth + thread-spawn overhead per invocation.
   - `_SendConsoleCommandImpl.handle()` (`backend/app/api/v1/routers/servers.py`) kept its SQLAlchemy `AsyncSession` open across `await provider.execute_command(handle, command)`.
2. **Local Zero-Login WebSocket Degrading to `• POLLING` (`websocket_endpoint`)**:
   - In loopback `local` zero-login mode (`token == ""`), `websocket_endpoint()` (`backend/app/websocket/endpoint.py`) resolved `local_claims` via `resolve_local_auto_auth()` but left `live_ctx = None`, skipping `_authorizer.set_user_context(user_id, live_ctx)`.
   - Once `ensure_local_admin_provisioned()` created `local-admin` in `onx.db`, `WSConnectionHandler._can_subscribe_resource_from_db()` (`backend/app/websocket/handlers.py`) saw `live_ctx is None` with `database_has_users(db) == True` and returned `PERMISSION_DENIED` for `server:*`, `server:<id>:console`, and `metrics:<id>`.
   - The frontend `WSClient` marked those channels `REJECTED`, degrading `effectiveConnectionState` to `DEGRADED`, displaying the yellow `• POLLING` badge, and triggering 3-second HTTP `GET /console` (`docker logs --tail 200`) polling contention.

## Decision

1. **Per-Server Persistent RCON Client in `DockerProvider`**:
   - Store per-server `PersistentRCONClient` instances in `DockerProvider._rcon_clients` keyed by `server_id` alongside `(host, port, password)`.
   - Reuse the cached `PersistentRCONClient` across `execute_command()` calls (`timeout=5.0`, `max_retries=2`, `retry_delay=0.2`); if `(host, port, password)` changes, close and replace the cached client.
   - Evict and close the cached client cleanly on auth/connection errors and across container lifecycle teardown (`_close_rcon_client()` called in `start()` before recreation, `stop()`, `destroy()`, and `_evict_rcon_state()`).
2. **Release SQLite Session Before RCON Network I/O**:
   - Exit `async with database.session_factory() as session:` in `_SendConsoleCommandImpl.handle()` immediately after loading the server record and constructing `ServerHandle`, before awaiting `provider.execute_command(handle, command)`.
3. **Populate `live_ctx` for Verified Loopback `local` WebSocket Connections**:
   - In `websocket_endpoint()`, after `resolve_local_auto_auth()` succeeds, load `live_ctx` via `load_user_model_with_roles()` + `load_user_auth_context()` (matching the JWT branch), with a fail-closed fallback `{**local_claims, "is_active": True, "db_resolved": True, "denied_permissions": [], "all_servers_access": True}` if the DB user lookup returns `None`, so `_authorizer.set_user_context(user_id, live_ctx)` runs before `handler.handle(...)`.
   - Preserve strict fail-closed rejection (`WS_1008_POLICY_VIOLATION`) for all non-loopback, spoofed-header, or unauthenticated remote WebSocket connections.

## Consequences

- **Positive**:
  - Warm console commands execute in ~5–50 ms over an already-authenticated loopback RCON socket with zero `Thread RCON Client` open/close churn.
  - No SQLite session is held open during RCON network I/O.
  - Local zero-login WebSocket connections authorize `server:*`, `server:<id>:console`, and `metrics:<id>` cleanly, restoring green `• LIVE` console streaming (`ConsoleStreamManager` `docker logs --follow`) and eliminating the 3s HTTP polling storm.
  - Zero new HTTP routes (`219/219` route contract unchanged) and zero database migrations (`b1e2100000035` unchanged).
- **Trade-off**:
  - Each active Docker server retains one idle loopback TCP RCON socket for console commands alongside `MetricsCollector`'s persistent RCON socket, closed deterministically on stop/destroy/eviction.

## Verified References

- `backend/app/modules/server/infrastructure/providers/docker.py` (`DockerProvider._rcon_clients`, `_close_rcon_client`, `_evict_rcon_state`, `execute_command`, `stop`, `destroy`, `start`)
- `backend/app/api/v1/routers/servers.py` (`_SendConsoleCommandImpl.handle`)
- `backend/app/websocket/endpoint.py` (`websocket_endpoint`)
- `backend/tests/servers/test_console_rcon.py` (`test_execute_command_persistent_rcon_reuse_invalidation_and_teardown`)
- `backend/tests/realtime/test_websocket.py` (`test_ws_local_zero_login_populates_live_ctx_and_authorizes_console_channels`)
- Amends [ADR-0029](0029-local-zero-login-and-fail-closed-exposure-gate.md)
