# Changelog

All notable changes to ONX Manager are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-14

### Added

- One branch **Console** covers **Unprovisioned**, **Stopped**, **Starting**, **Running** and **Crashed**. Choose **Fresh World** or a saved **Data Template** inline before using **Start** in the header. Live metrics include CPU, RAM, TPS, players and uptime.
- Edit **Settings**, **Files → Configs** and **Plugins/Mods** on a running non-main branch. `RepoLeaseManager` serializes worktree edits. The restart notice (`LiveSyncBanner`) flags pending changes; restarting syncs the selected commit and preserves branch worlds.
- **Modpack Install** runs as a tracked background operation. Browse Modrinth in the Marketplace’s **Modpacks** tab or select a local `.mrpack` or CurseForge `.zip`.
- **Change Version** runs in the background by default in the panel, with six progress stages for live upgrades, including **Back up the server and merge changes** (`BACKUP_AND_MERGE`). Resolve merge conflicts in the wizard.
- **World rehearsal** for forward Minecraft upgrades in Advanced Mode test sandboxes. The opt-in `--forceUpgrade` pre-pass checks chunk conversion on an isolated copy; chunk and region errors also fail the startup-log health check.
- Live CPU and RAM metrics while Minecraft is still starting.
- The desktop launcher can copy the install command and remember **Start Local Panel automatically**. Closing the window or switching to **Remote VPS** leaves the Local Panel running. Use **Stop Panel** to cancel startup or stop it, or **Quit & Stop Local Panel** in the tray to exit both.
- Six semantic skins share 63 `@theme inline` color aliases (61 base palette tokens plus the 2-token solid danger pair). Open operation details on demand in a centered dialog (`OperationDetailsModal`).

### Changed

- `main` is unprotected by default. Enable protection explicitly. Restores create new commits instead of rewinding history.
- UPnP port forwarding now uses `miniupnpc`.
- Electron 45.6.1 isolates the in-memory launcher from persistent Local Panel and per-profile Remote VPS partitions.
- SQLite uses WAL with foreign keys enforced at schema revision `b1e2100000039`. The route contract covers 226/226 routes (225 HTTP + 1 WebSocket).

- **Create Server** has a dedicated **Modpack** path that requires selecting and installing a pack. The installer opens automatically after asynchronous Forge or NeoForge provisioning. Forge creation now offers Minecraft 1.17.1–1.20.1 only.
- New modpack servers default to 4–6 GB of RAM when the host has room. The pack name fills the editable MOTD without changing the server name, and a valid pack icon becomes the server icon.
- Routine Stop, add-on Uninstall, and backup schedule deletion use a two-click **Sure?** confirmation instead of a blocking dialog.
- The unified console retains its filters and display state when navigating away. **Clear** hides logs without bringing back older lines on repeat clicks; **Show All Logs** restores hidden history.
- Native installers show updating single-line progress by default; use `--verbose` or `-VerboseOutput` for full command output. The minimum is Node.js 20.19+ (20.x) or 22.13+ (22.x), and the Windows browser shortcut is named **ONX Manager (Web)**.

### Fixed

- `RuntimeSupervisor` reattaches to running containers at panel startup. `MetricsCollector` continuously detects unexpected exits on `main` and branches without racing lifecycle leases.
- The Console stops replaying logs from dead containers, removes duplicate lines and avoids repeated scroll jumps.
- Branch exports respect `white-list` and `enforce-whitelist` in `server.properties`. **Runtime Info** and add-on **Config** resolve against the selected branch instead of `main`.
- Playit preserves the `main` hostname after a crash and allows time for SRV records to propagate. Stopped branches defer exposure (`PENDING_START`) and sync the game port on start.
- Archive timeouts scale with size. Change Version verifies recovery data before changing the live server and automatically rolls back if the five-check Health Gate fails.
- Live and branch servers use Docker’s `.State.StartedAt` and `docker logs --since` for readiness, so a previous boot’s logs no longer mark a starting server **Online**.
- The Health Gate checks the reported Minecraft version against `target_mc`. Cross-version or cross-loader upgrades no longer reuse the old loader build and hit stale-build 404s. NeoForge `1.20.1-*` builds and automatic Fabric loader cache creation resolve correctly.
- Forge and NeoForge mods with `displayTest = "NONE"` are no longer misclassified as client-only. Compatibility matrices omit `#optional:` rows for uninstalled dependencies.
- Modpack replacement protects host-managed `server.properties` values (Class D) and respects protected `main` in Advanced Mode.
- Modpack downloads time out and retry across available mirrors instead of getting stuck. The Marketplace only lists Modrinth modpacks that support servers.
- Console parsing recognizes `[INFO]` correctly. **Copy** and **Download** use the current filtered output, including live lines.
- Windows installation retries moving portable Node.js files held by Defender and falls back to copying them.

### Security

- Browser sessions use `HttpOnly; SameSite=Lax; Secure` cookies and CSRF protection. Refresh tokens rotate atomically; reuse revokes the session. Single-use WebSocket tickets expire after 30 seconds.
- `onx_` API keys grant only the intersection of the user's permissions and the key's scope. VPS setup hands off to `/login` after bootstrap token use. Compose keeps backend ingress private.
- Redact `rcon.password` in `server.properties`. Downloads use a 20-host allowlist with redirect and DNS validation to prevent SSRF.
- File operations guard against symlink and path-swap races with `O_NOFOLLOW` and `dir_fd` on POSIX and `safe_paths.py` checks for reparse points and junctions on Windows.
- Cloudflare TCP uses connector-only credentials and fails closed with `INGRESS_CHANGED` when the game port no longer matches the configured ingress.

## [0.1.0] - 2026-11-26

Tagged `v0.1.0` baseline. The first public release milestone is [`v0.1.1`](docs/roadmap/v0.1.1.md).

### Added

- **Server Creation & Lifecycle Management**: Create, import (directory scan or `.zip` upload), start, stop, restart, and delete Minecraft servers across **Vanilla, Paper (Fill v3), Spigot, Purpur, Fabric, Forge, NeoForge, and Quilt** with live step/ETA provisioning telemetry, deterministic Java runtime selection, `spawn-protection=0` default, companion port publishing, and non-destructive provisioning retry.
- **Hardened Docker Runtime**: Containerized Minecraft execution with `--cap-drop=ALL`, `--security-opt=no-new-privileges:true`, `--pids-limit`, non-root UID/GID mapping, `/data`-only bind mounts, loopback-only RCON, memory/CPU caps, host resource budget admission control (`GET /api/v1/monitoring/host-resources`), multi-worker lifecycle leases, and opt-in Docker-outside-of-Docker (DooD) support.
- **Simple & Advanced Mode (Git & Versioning)**:
  - **Simple Mode** for zero-friction server hosting with fast configuration management.
  - **Advanced Mode** (Linux/macOS) with per-server Git repositories, working branches, protected `main`, structured 3-way config merges (`YAML`, `TOML`, `JSON`, `.properties`), encrypted live-data snapshots, `${ONX_SECRET_*}` secret vault with automatic secret scanning, isolated branch test containers, GitHub sync/webhooks, and live **Simple ↔ Advanced** conversion.
- **Change Version with Compatibility Checks & 5-Check Health Gate**: Modrinth compatibility verification across installed plugins/mods with transitive dependency checking, pre-upgrade pinned rollback backups, a 5-check verification gate (startup log readiness, live Minecraft SLP status & version check, RCON world flush, `level.dat` integrity check, and optional public reachability check), and automatic rollback on failure.
- **Plugins, Mods & Modpacks**:
  - In-shell Modrinth marketplace and project detail pages with strict **Plugins** vs **Mods** separation and dual `Plugin · Mod` project support.
  - Modrinth-style Game Version + Loader pickers, deterministic version matching, 2-option dependency installation, and universal `.jar` upload validation.
  - **Modrinth (`.mrpack`) & CurseForge Modpack Installation**: Content-addressed artifact caching (CAS) with concurrent downloads, branch-scoped installs in Advanced Mode, clean modpack-over-modpack replacement with world-safety warnings, and lenient JSONC config parsing.
  - **Offline-First Mod Icons**: Embedded JAR icon extraction, local disk icon cache, and drag-and-drop custom icon override.
- **Live Console, Telemetry & Change History**: WebSocket live console streaming (`stdout` + `stderr` deduplicated, including full `• LIVE` channel authorization in loopback `local` zero-login mode) with low-latency persistent RCON execution (`PersistentRCONClient` reuse with zero connect/disconnect churn and pre-I/O DB session release), real-time CPU/RAM/MSPT→TPS/player metrics, Prometheus `/metrics`, configurable alert rules, and branch-aware server Change History.
- **Sandboxed File & Log Manager**: Directory browsing, live-state inspection, syntax-highlighted editor, upload/download, and strict symlink/path-traversal protection.
- **Encrypted Backups & Visual Scheduling**: Local snapshots and chunked AES-256-GCM envelope-encrypted archives with SHA-256 verification, upgrade-pinned delete protection, local or S3-compatible storage, and a visual schedule picker.
- **Network Exposure**: Built-in **Playit.gg** tunnel management (clearing stale tunnel IDs on disable and ignoring deleted-server orphan rows when computing agent desired state), **Cloudflare Named & Quick Tunnels** (with auto-provisioned portable `cloudflared`), **UPnP** port forwarding with CGNAT detection, companion ports (Voice Chat, Geyser, Dynmap), per-branch exposure isolation, and SSRF-safe live Minecraft SLP reachability probing.
- **Security & Zero-Trust Access Control (RBAC v2)**: Username-based GUI `/setup` (`LOCAL` or invite-only `GLOBAL`), passwordless loopback `local` desktop mode with password gating before external tunnels or `0.0.0.0` binding, RS256 JWT, Argon2id passwords, scoped `mcs_` API keys, and 4-tier RBAC (`owner`, `admin`, `server_admin`, `viewer`) with per-user permission overrides (`denied_permissions`) and multi-server invites. The route contract inventories **219 live routes**; it does not by itself verify authorization behavior.
- **Frontend Web Panel & Electron Desktop App**:
  - React 19 + TypeScript 5.5 + Tailwind CSS v4 SPA with semantic design tokens, multi-skin theming with WCAG AA contrast checks, app-wide fast search, root `<ErrorBoundary>` isolation, and unified `AppShell` / `ServerShell` navigation.
  - Lightweight Electron desktop shell (`desktop/`) with launcher-scoped IPC security, native edit context menu, Local backend auto-supervision (`uvicorn --loop asyncio` for Linux/systemd DNS stability and automatic fallback to `launcher.html` on unexpected backend crashes), and Remote VPS switcher (`Ctrl+Shift+K`).
- **Native Installers & CLI**: Cross-platform `install.sh` (VPS `systemd` or Local Desktop), `install.ps1` (Windows), automatic portable Node.js 22 LTS and `cloudflared` provisioning, `onx` CLI, and `launcher.py` with Python 3.12 environment handling and Alembic schema compatibility verification (`b1e2100000035`, 55 migrations).

### Fixed

- **Modpack Dependency Rescue**: Rescue required transitive Fabric/Quilt hard dependencies in `.mrpack` archives even when their manifest entry is tagged `env.server: "unsupported"`, preventing missing-dependency crashes on server boot.
- **Advanced Mode Upgrades & Rollback Consistency**:
  - Decode `git show <commit>:onx-jars.lock.json` output to UTF-8 `bytes` before lockfile validation and fail closed when an explicit target commit lockfile is missing or invalid so post-merge upgrades always stage the target server JAR and LEC instead of falling back to disk.
  - Copy the Purpur LEC `libraries/` tree during clean export alongside `cache/` and `versions/`.
  - Keep `HEALTH_GATE` active until verification succeeds (never advancing to `FINALIZE` on failure) and guard `OperationStepper` so steps with any failed health check always render as `FAILED`.
  - Synchronize the local main worktree, host-state lockfile, and live `onx-jars.lock.json` back to `prev_sha` when rolling back `refs/heads/main`.
  - **Branch-Aware Upgrade Target Policy & Per-Branch Isolation**: Isolate each Advanced Mode branch's Minecraft version, loader, and addons from its own lockfile; upgrade offline non-`main` branches directly in-place while protecting `main` and online branches via isolated `upgrade-*` staging branches; surface structured dirty-worktree merge recovery actions and force-delete support for unmerged branches.
  - **Upgrade `HEALTH_GATE` Console Handoff & Live Re-Attach**: Automatically navigate from Settings to the live Console with the right-docked upgrade progress drawer when `HEALTH_GATE` boots the upgraded container (Simple & Advanced Mode), and immediately re-attach live container logs with early boot output across container recreation without `"Offline"` or daemon error leaks.
- **Self-Healing Stale Branch Runtime Reconciliation**: Reconcile crashed or stopped branch runtimes against live Docker container state across backend startup, `/api/v1/servers/reconcile`, host RAM budget/admission checks, and branch status queries, preventing dead branch containers from leaking allocated RAM or blocking new server starts.
- **Transparent Rollback & Restore-to-Live Pipeline**: Run manual Restore-to-Live and Undo-Last-Deploy as tracked background operations with local CAS/LEC cache verification, configured `health_gate_boot_timeout_seconds` support, accurate `ROLLED_BACK` error reporting (fixing false-positive success banners and stale `LIVE` badges), cross-version file cleanup, full metadata/ref synchronization, and automatic navigation to the live Console on `HEALTH_GATE`.

