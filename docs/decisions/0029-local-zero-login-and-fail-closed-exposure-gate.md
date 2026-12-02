# ADR-0029: Loopback `local` Zero-Login Mode with Fail-Closed Exposure Gating

**Status**: Accepted (Implemented)  
**Date**: 2026-11-23  
**Author**: Project Owner  

> **Amendment (v0.1.0):** See [ADR-0037](0037-persistent-console-rcon-and-local-ws-auth-context.md) for WebSocket `live_ctx` parity in loopback `local` zero-login mode (`websocket_endpoint` populates `live_ctx` via `load_user_auth_context` so `server:*`, `server:<id>:console`, and `metrics:<id>` stream `• LIVE` without degrading to `• POLLING`).

## Context

Desktop and personal-machine users running ONX Manager locally on `127.0.0.1` experienced unnecessary friction from mandatory email/password registration before launching a local Minecraft server. However, allowing passwordless access must never permit unauthenticated remote access if the user later binds to `0.0.0.0` or enables a Cloudflare/Playit tunnel.

## Decision

Implement username-only authentication and a **fail-closed `local_zero_login` mode** in `backend/app/core/local_auth.py`:

1. **Username-Only Identity**: Make `users.email` nullable (`b1e2100000033`) so Owner setup and login require only a username and password.
2. **Strict Loopback Auto-Auth (`local` Profile Only)**: When `ONX_DEPLOYMENT_PROFILE=local` and the panel is bound strictly to loopback (`127.0.0.1` / `::1`) without a configured password, `compute_auth_mode()` returns `"local_zero_login"` and `resolve_local_auto_auth()` authenticates strict loopback requests automatically.
3. **Header & Origin Hardening**: `is_strict_loopback_request()` rejects any request with proxy forwarding headers (`has_proxy_forwarding_headers()`) or non-loopback `Host` headers (`is_loopback_host_header()`), failing closed with HTTP `401`.
4. **Fail-Closed Exposure Gate**: `require_password_configured_for_exposure()` blocks enabling external panel tunnels or non-loopback `0.0.0.0` binding with HTTP `403` (`PASSWORD_REQUIRED_FOR_EXPOSURE`) until credentials are configured via `POST /api/v1/setup/credentials` (`ConfigureCredentialsModal.tsx`).

## Consequences

- **Positive**: Instant zero-login UX for local desktop users while preserving zero-trust security before any network exposure.
- **Trade-off**: Reverse-proxying a `local` profile instance without configuring a password is intentionally blocked (`401`).

## Verified References

- Commit `75f6947` (`feat(auth): username-only auth, fail-closed local zero-login, and exposure password gate`)
- `backend/app/core/local_auth.py`, `backend/app/core/exceptions.py` (`PASSWORD_REQUIRED_FOR_EXPOSURE`)
- Alembic migration `b1e2100000033_username_auth_and_local_zero_login.py`
- `frontend/src/components/auth/ConfigureCredentialsModal.tsx`
