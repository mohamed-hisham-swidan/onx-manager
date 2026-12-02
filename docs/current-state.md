# Current System State (`onx-manager` v0.1.0)

Updated: 2026-12-02 (Release **`v0.1.0`**, Alembic head **`b1e2100000035`**, **`219`** live HTTP routes)

## Database & Migrations

- **Head Revision:** `b1e2100000035` (`b1e2100000035_rbac_v2_overrides_and_multi_server_invites.py`, 55 total revisions)
- **Previous Head:** `b1e2100000034`
- **`RELEASE_MINIMUM_DB_REVISION` / `EXPECTED_ALEMBIC_HEAD`:** `b1e2100000035` (`backend/app/core/persistence/db_revision.py`)
- **Latest Schema Highlights (`b1e2100000035`):**
  - **RBAC v2:** Canonical 4-tier roles (`owner`, `admin`, `server_admin`, `viewer`), per-user `denied_permissions` overrides, all-servers access toggle, and multi-server invitation grants.
  - **`b1e2100000034` (prior):** `server_exposure` composite unique `(server_id, branch_name)` with Cloudflare/ephemeral fields, and `server_branches` pending-merge-on-restart tracking.

## Network Exposure & Tunneling

- **Startup Bind Resolution (`launcher.py`, `backend/app/core/settings_store.py`):** Loads host/port precedence (`CLI/env override > config/settings.yaml > 127.0.0.1:8000`) so `BIND_MISMATCH` clears after restart on `0.0.0.0` while Cloudflare and `playit.gg` remain loopback-bound.
- **UPnP IGD & CGNAT Detection (`backend/app/modules/exposure/infrastructure/upnp.py`):** Queries `GetExternalIPAddress`, rejects RFC1918/RFC6598/loopback/link-local addresses with `CGNAT_DETECTED`, validates port range `1..65535`, and cleans up port mappings on teardown.
- **Cloudflare Panel & Branch Tunnels (`cloudflared.py`, `commands.py`):** Injects permanent tunnel tokens exclusively via `TUNNEL_TOKEN` environment variable (never CLI argv or `GET` responses), supports zero-config ephemeral `*.trycloudflare.com` previews, and terminates child processes cleanly.
- **Live Reachability Probe (`?probe=true`):** Performs an SSRF-protected live Minecraft Server List Ping (SLP) probe with DNS resolution checks blocking loopback, private, link-local, and cloud-metadata IP ranges.
- **Playit.gg Lifecycle & Runtime Stability (`ADR-0038`):** Disabling exposure clears `playit_tunnel_id` on targets (`aggregate.py`), `compute_desired_agent_running()` filters out orphaned rows for deleted servers, all `uvicorn` entrypoints enforce `--loop asyncio` to avoid `uvloop`/`libnss_resolve` `SIGABRT` crashes on modern Linux, Electron automatically falls back to `launcher.html` on unexpected local backend crashes, and the frontend mounts a root `<ErrorBoundary>`.

## Multi-Tab Branch Isolation & Lifecycle (Advanced Mode)

- **Shared Branch Context (`frontend/src/layouts/ServerShell.tsx`, `ServerBranchContext.tsx`, `Sidebar.tsx`):** Persists per-server active branch, preserves `?branch=` across server tabs, and scopes header status badges and Start/Stop/Restart actions to the active branch container when `branch != "main"`.
- **Persistent-Stop / Explicit-Destroy Branch Containers:** Stopping a branch runtime halts the Docker container, tears down branch exposure, and unlocks the worktree while retaining its export directory and port allocation for log inspection and fast resume. Destroying removes the container, wipes the export tree, and frees ports.
- **Branch-Aware Console, Plugins, Settings & Exposure:**
  - **Console:** `GET /console?branch=` and `POST /command?branch=` isolate logs and RCON execution per branch; `DockerProvider` reuses per-server `PersistentRCONClient` connections (with credential-change invalidation, stop/destroy teardown, and DB session release before RCON I/O) and loopback `local` zero-login WebSocket sessions populate `live_ctx` for full `• LIVE` streaming (`ADR-0037`).
  - **Plugins & Mods:** Working branches manage branch-scoped addon lockfiles with uncommitted-change indicators while protecting `main` from direct mutation.
  - **Settings:** Separates branch-scoped properties/runtime from server-wide settings; `main` edits queue onto `settings/...` branches and auto-merge on next server restart (`DELETE /settings/pending` to discard).
  - **Exposure:** Per-branch `(server_id, branch_name)` exposure targeting each branch container's host port set, with automatic teardown on branch stop/destroy/delete.
  - **Change History & Files:** Branch mutations record branch-attributed events in `server_activity_logs`; non-`main` live runtime state files are clearly marked `main`-owned and read-only.
- **Simple Mode Invariant:** Simple Mode remains completely Git-free (`/versioning/*` returns HTTP 409).

## Git & Versioning, Modpacks & Change Version

- **Git & Versioning (Advanced Mode):** Shared branch context across server tabs (`?branch=`), persistent-stop / explicit-destroy branch containers, branch-scoped console/plugins/mods/settings/exposure, and Simple Mode remaining completely Git-free (`/versioning/*` returns HTTP 409).
- **Change Version:** Compatibility checks across installed plugins/mods with transitive dependency resolution, pre-upgrade pinned rollback backups, 5-check health gate, and automatic rollback on failure.
- **Modpacks & Offline-First Mod Icons:** `.mrpack` (Modrinth) and CurseForge modpack `.zip` installs with CAS secondary hash index and 8-way concurrent downloads, branch-scoped installs in Advanced Mode, clean modpack-over-modpack replacement with world-safety warnings, lenient JSONC config parsing, and offline-first embedded JAR icon extraction with local disk caching and custom icon drop (zero DB migrations).
- **App-Wide Fast Search:** Overhauled search matching and shared `SearchInput` UX across the panel.

## Core Safety Invariants

- **Route/Permission Contract:** `219` live FastAPI routes matched 1:1 against `contracts/permissions.yaml`.
- **Path & File Safety:** `backend/app/core/allowlist.py` enforces canonical relative paths (`validate_canonical_relpath`), symlink-safe file descriptor opens (`open_safe_path_fd`), and root containment (`resolve_safe_disk_path`).
