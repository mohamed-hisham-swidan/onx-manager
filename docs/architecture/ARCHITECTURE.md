# Architecture Overview

**Scope:** Runtime topology, backend modules, frontend, desktop shell, deployment, and quality gates.

The baseline describes the current `v0.1.0`-based checkout, including unreleased changes on `master`; it does not imply that post-tag changes are part of `v0.1.0`. Accepted target changes are listed separately below.

Cross-references: [Database](DATABASE.md) · [Security](SECURITY.md) · [Frontend](FRONTEND.md) · [API](../API.md) · [Access and first-run matrix](../DEPLOYMENT.md#access-and-first-run-matrix) · [Development](../DEVELOPMENT.md) · [Server Lifecycle](LIFECYCLE.md) · [Providers](PROVIDERS.md)

ONX Manager is a single-process FastAPI application for managing Docker-hosted Minecraft servers, with a React SPA and an Electron shell. The baseline route inventory covers **219 routes**: **218 HTTP** routes and one WebSocket route (`/ws`). [`scripts/check-route-contract`](../../scripts/check-route-contract) verifies inventory shape against [`contracts/permissions.yaml`](../../contracts/permissions.yaml), not runtime authorization. See [contract ownership](../../contracts/README.md).

---

## System Context

```mermaid
flowchart TB
    B["Browser SPA<br/>React + Vite"]
    E["Electron Desktop App<br/>Local Panel or Remote VPS"]

    subgraph FastAPI["FastAPI Backend (single async worker · uvicorn --loop asyncio)"]
        API["FastAPI app<br/>HTTP REST + /ws"]
        BUS["CommandBus / QueryBus / EventBus<br/>InProcessQueue + APScheduler"]
    end

    DB["SQLite"]
    DOCKER["Docker Engine<br/>hardened Minecraft containers"]
    SD["Server data"]
    HS["Host-State (0700)<br/>repos · CAS · LEC · vaults · journals · locks · templates"]
    EXT["External integrations<br/>Modrinth · CurseForge · GitHub<br/>Cloudflare Tunnel · playit.gg · UPnP"]

    B -->|"HTTP(S) / WS(S)"| API
    E -->|"HTTP(S) / WS(S)"| API
    API --> BUS
    BUS --> DB
    BUS --> DOCKER
    DOCKER -->|"/data bind mount"| SD
    BUS --> HS
    BUS -.-> EXT
```

Direct local access uses `http://` and `ws://`. An outer TLS-terminating proxy can serve `https://` and `wss://`; Compose itself does not provide TLS. The native backend binds `127.0.0.1:8000` by default. In Compose, Nginx serves the SPA on port 80 and proxies `/api/`, `/ws`, and `/health` to `backend:8000`; the baseline also publishes the backend's port `8000` directly, bypassing Nginx. See [Deployment](../DEPLOYMENT.md) for the exposure risk and ingress guidance.

SQLite is the deployment database (`sqlite+aiosqlite`); see [Database Architecture](DATABASE.md) for configuration and PostgreSQL limitations. Minecraft execution is Docker-only: `DockerProvider` launches hardened containers, and no host `tmux` or Win32 server provider is active. Background work runs through `InProcessQueue` and APScheduler in the same async worker.

---

## Repository & Layered Architecture

```text
backend/app/
├── main.py                     # App factory, lifespan, router registration, task wiring
├── registration.py             # Command/query handlers, middleware, event subscribers
├── api/
│   ├── deps.py                 # Dependency injection and authorization guards
│   ├── errors.py               # Global exception mapping
│   └── v1/
│       ├── middleware/         # auth, audit, rate-limit, request-id, SPA static
│       ├── routers/            # 20 router modules
│       └── schemas/            # Pydantic request/response models
├── core/
│   ├── authorization.py        # RBAC v2 live authorization and scope mapping
│   ├── auth_utils.py           # Token parsing and live auth-context helpers
│   ├── command_bus.py          # CommandBus, CommandResult, busy-retry middleware
│   ├── query_bus.py            # QueryBus middleware and handler dispatch
│   ├── event_bus.py            # Async EventBus with retry and dead-letter queue
│   ├── exceptions.py           # Error hierarchy and HTTP mapping helpers
│   ├── fs_utils.py             # Path-containment helpers
│   ├── idempotency.py          # Idempotency middleware/store
│   ├── persistence/            # Engine, Base ORM, UoW, reconciler, DB revision
│   ├── allowlist.py            # Allow-list v2.3 and open_safe_path_fd
│   ├── host_state.py           # Authoritative 0700 host-state layout
│   ├── http_client.py          # Shared aiohttp client
│   ├── container_hardening.py  # Shared Docker hardening and validation
│   ├── resource_budget.py      # Profile-aware RAM/CPU admission budgeting
│   ├── saga.py                 # Saga orchestration primitives
│   ├── config.py               # AppSettings / ONX_* / MCS_* sources
│   ├── settings_store.py       # Runtime dynamic settings
│   ├── identity.py             # Branding, paths, process/database identities
│   ├── local_auth.py           # Local zero-login and exposure gating
│   ├── security.py             # Argon2id, hashing, API-key helpers
│   ├── security_files.py       # Secret-file permission guards
│   ├── process_utils.py        # Cross-platform process inspection/tree kill
│   ├── platform_lock.py        # FD CLOEXEC and file locking
│   ├── bootstrap_token.py      # Bootstrap-token lifecycle
│   ├── logging.py              # Structured logging
│   ├── timeutil.py             # UTC ISO-8601 normalization
│   └── version.py              # Single-source application version
├── modules/                    # 13 modules: 10 layered + 3 flat support
│   ├── server/                 # Server domain, Docker provider, reconciliation
│   ├── versioning/             # Git engine, CAS/LEC, refresh, branches, modpacks
│   ├── operations/             # Tracked multi-step operations
│   ├── activity/               # Per-server/per-branch activity and audit logs
│   ├── backup/                 # Tier-1/Tier-2 backups and restore
│   ├── auth/                   # Users, JWT, RBAC v2, invites, API keys
│   ├── health/                 # Health evidence and crash diagnostics
│   ├── plugin/                 # Minecraft plugin/mod marketplace domain
│   ├── monitoring/             # Docker stats, psutil fallback, persistent RCON
│   ├── exposure/               # playit.gg, Cloudflare, UPnP exposure
│   ├── event_store/            # Residual support package; no active event-store write pipeline
│   ├── shared/                 # Flat support: shared domain primitives
│   └── storage/                # Flat support: local/S3 storage adapters
├── services/
│   └── backup_orchestrator.py  # Cross-module backup orchestration
├── tasks/                      # InProcessQueue, scheduler, task definitions
└── websocket/                  # Endpoint, manager, dispatcher, auth, serializers
```

The count covers `backend/app/modules/`: 10 layered modules and three flat support modules. Other packages such as `api`, `core`, `services`, `tasks`, and `websocket` are separate namespaces, not additional domain modules.

The 20 router modules are `activity`, `auth`, `backups`, `conversion`, `exposure`, `files`, `health`, `invites`, `marketplace`, `modpacks_upgrades`, `monitoring`, `operations`, `plugins`, `schedules`, `servers`, `settings`, `setup`, `software`, `users`, and `versioning`.

`main.py` registers **23 routers**: 22 from those 20 modules plus `/ws` from `websocket/endpoint.py`. Versioning has separate routers for its main API and GitHub webhooks; modpack installation and Change Version share a router, with a separate Loader Environment Cache router. The app also declares `/health`, `/metrics`, and `/.well-known/jwks.json` directly.

### Layering and boundary rules

```mermaid
flowchart LR
    API["api/"] --> APP["application/"]
    APP --> DOM["domain/"]
    API --> INF["infrastructure/"]
    INF --> DOM
    CORE["core/"] -.-> API
    CORE -.-> APP
    CORE -.-> INF
    CORE -.-> DOM
```

Domain code does not import application, infrastructure, or API modules. Application code does not import API code, and infrastructure implements domain ports. Cross-module collaboration uses domain events or shared value objects. One pragmatic adapter exception exists: `BranchRuntimeService` imports server ORM models and the monitoring RCON client while orchestrating branch containers.

`websocket/` owns the protocol and connection registry; Minecraft console streaming is implemented in `server/infrastructure/console_stream.py`.

---

## Core Backend Patterns & Guarantees

### CQRS and middleware order

Commands, queries, and events use separate buses:

- `CommandBus` returns `CommandResult` and executes through ordered middleware.
- `QueryBus` dispatches through ordered middleware.
- `EventBus` is asynchronous, retries subscribers with backoff, and overflows failures into a bounded dead-letter queue.

Command middleware order is fixed:

1. `IdempotencyMiddleware` — deduplicates retried commands by idempotency key.
2. `DatabaseBusyRetryMiddleware` — retries transient SQLite lock/busy failures.
3. `ServerLifecycleLockMiddleware` — acquires the DB-backed server lifecycle lease.

The lifecycle lease uses a **90-second TTL** and **25-second heartbeat**, with `ContextVar` reentrancy for nested commands. When both lifecycle and repository locks are needed, the order is `ServerLifecycleLeaseManager` first, then `RepoLeaseManager` with a monotonic `fencing_token` and optional host `flock`.

### Unit of Work and events

The `UnitOfWork` collects domain events and publishes them only after a successful database commit. On rollback, no events collected by the unit of work are published.

### Sagas

`SagaOrchestrator` provides compensation-aware workflows for backup orchestration and refresh/rollback.

### Validation

Validation has two layers:

1. Pydantic v2 request schemas reject invalid input at the HTTP boundary with structured `422` details.
2. Domain value-object constructors enforce invariants and raise `ValueError` or `InvalidValueError` before invalid state reaches persistence.

### Host-state and Allow-list v2.3

Panel-owned artifacts live outside container-writable `/data` under an authoritative `0700` host-state root:

- `server-meta/` — authoritative server host lockfiles (`onx-jars.lock.json`)
- `cas/` — SHA-256 artifact content-addressed store
- `lec/` — Loader Environment Cache
- `class-c-vault/` — encrypted Class-C snapshots
- `repos/` — native bare/worktree Git repositories
- `locks/` — repository lease/write locks
- `journal/` — refresh and directory-swap journals
- `quarantine/` — rejected/untrusted artifacts
- `data-templates/` — quiescent server data templates

Allow-list v2.3 classifies paths into:

- **Class A** — code/JARs; CAS plus `onx-jars.lock.json`
- **Class B** — configuration; Git-tracked, with files over 1 MiB and up to 16 MiB routed to the CAS
- **Class C** — runtime/world/player state; encrypted vault snapshots
- **Class D** — ignored ephemeral files
- **Class E** — forbidden/hostile paths

Traversal uses `open_safe_path_fd` with descriptor-relative, no-follow semantics and `(st_dev, st_ino)` identity checks to avoid TOCTOU races.

### Docker-only runtime, hardening, and reconciliation

`DockerProvider` is the sole local Minecraft runtime. Container spawns share the hardening contract:

- `--cap-drop=ALL`
- `--security-opt=no-new-privileges:true`
- `--pids-limit=2048`
- non-root container UID/GID
- a single `/data` bind mount

`ResourceBudgetService` checks profile-aware host RAM/CPU before container start; it does not provide shared per-device peak disk reservations or complete cgroup headroom accounting.

`FilesystemReconciliationService` treats the filesystem as the source of truth and runs the pipeline methods `_scan_filesystem`, `_build_plan`, and `_execute_plan`. It supports dry-run planning, identity repair, write-ahead identity writes, and startup/refresh reconciliation.

Live and branch readiness use Docker’s `.State.StartedAt` as the boot boundary and read `docker logs --since <StartedAt>`. A previous boot’s `Done` line cannot make the current boot look ready. Docker liveness and Minecraft readiness are separate: the panel can report `starting` while container CPU and RAM metrics are already streaming.

Runtime reconciliation covers server state, orphan safety checks, and stale branch runtimes. `reconcile_stale_branch_runtimes` checks Docker liveness before clearing or repairing branch-runtime rows, so dead containers do not leave ghost runtimes behind. Legacy `tmux`/`/proc` orphan checks remain as fail-safe cleanup paths even though host process providers were removed.

---

## Software Support

| Workflow | Software | Notes |
|---|---|---|
| Create a server | Vanilla, Paper, Purpur, Spigot, Fabric, Forge, NeoForge, Quilt | Installer-based Forge and NeoForge must be created in Simple Mode. Forge creation accepts Minecraft 1.17.1–1.20.1. |
| Change Version | Paper, Purpur, Fabric, Forge, NeoForge, Quilt | Requires a POSIX backend. These are target choices, not a list of accepted source types. The wizard defaults Spigot, Bukkit, and Folia sources to Paper. |
| Install a modpack | Fabric, Forge, NeoForge, Quilt | Requires a POSIX backend. Select a Modrinth catalog version or upload a Modrinth `.mrpack` or CurseForge `.zip`. |

**Modpack** is a dedicated path in Create Server. Existing servers support Simple Mode installs and branch-aware installs in Advanced Mode; `main` remains protected.

---

## Domain Subsystems

### Simple vs. Advanced Modes & Git Versioning

Simple Mode runs servers without Git. Advanced Mode adds Git-backed versioning and requires a POSIX backend; a native Windows backend supports Simple Mode only. `main` is protected; environment promotion uses Clean Export plus Live Refresh instead of in-place mutation of live files.

Key capabilities:

- Native Git repositories and worktrees under host-state.
- Clean Export builds a deterministic staged `/data` tree with `.onx-complete.json`.
- Refresh uses a directory exchange when available or two journaled renames (`live → live.prev`, then `staging → live`); startup recovery does not cover every manual-restore journal.
- Triad rollback spans Class A+B files, Class-C snapshots, and Class-E paths using the relevant pre-upgrade backup for Class E. A health-gate failure can trigger rollback; a job ID or recorded phase alone does not prove that the previous generation is recoverable.
- Isolated branch runtimes via `BranchRuntimeService`, with atomic port-set allocation, ephemeral Class-C overlays, and stale-runtime reconciliation.
- Quiescent `DataTemplates` with a 60-second cap on RCON `save-off` and startup `save-on` recovery.
- Structured 3-way merge for YAML/TOML/JSON/Properties plus `diff3` (`merge_engine.py`).
- AES-256-GCM Class-C snapshots and encrypted secret vaults, with secret scanning before commit.
- GitHub sync, non-fast-forward `main` guards, credential scrubbing, `GitHubVault`, HMAC-verified webhooks, and durable `github_webhook_deliveries`.

```mermaid
flowchart LR
    A["Verify local CAS / LEC"] --> B["Build Clean Export stage"]
    B --> C["Journaled swap"]
    C --> D{"Health gate enabled?"}
    D -->|"yes"| E["Run 5-check health gate"]
    D -->|"no"| F["Finalize"]
    E -->|"pass"| F
    E -->|"fail"| G["Automatic triad rollback"]
```

### Isolated Bot-Testing Subsystem

Versioning test runs exercise a selected commit in an isolated branch runtime rather than on the live server. The Node.js Mineflayer harness connects as Minecraft clients; on supported Paper and Purpur runtimes, the FakePlayer-Next driver uses RCON to control server-side test players. The test pipeline collects logs and assertion results from the isolated run.

### Modpacks, Marketplace & Change Version

The global Marketplace separates **Plugins**, **Mods**, and **Modpacks**. Plugin and mod installs target compatible servers; Marketplace modpacks start a new server through the Modpack creation path. Server-scoped catalog views stay constrained to the applicable add-on type.

- Modrinth and CurseForge archive parsers with quarantine, and a Loader Environment Cache that supports Change Version. See [Software Support](#software-support) for supported formats and loaders.
- CAS secondary hash index and concurrent download support.
- **16 direct** HTTPS download hosts and **20 effective** hosts when the four GitHub-specific hosts are included; every redirect hop is validated.
- Embedded JAR mod icons with a persistent disk cache and no database migration.
- Hash-only Modrinth compatibility matrix with transitive dependency BFS.

The upgrade health gate is a **5-check** evaluator ([ADR-0015](../decisions/0015-upgrade-health-gate-and-portable-sandboxes.md)):

1. Startup-log readiness, including chunk, region, and `WorldUpdater` error scanning (`startup_log`).
2. Pure-Python local Server List Ping (SLP), asserting the expected Minecraft version (`target_mc`) when supplied.
3. RCON `save-all flush` when enabled.
4. **World Metadata (`level.dat`)** (`world_nbt`): NBT `DataVersion` integrity and bounded dimension checks, not region conversion.
5. Optional external network reachability (warning-only when checks 1–4 pass).

[ADR-0020](../decisions/0020-opt-in-world-rehearsal-and-chunk-error-scanning.md) defines an opt-in, forward-only `--forceUpgrade` pre-pass for Advanced Mode test sandboxes. It uses a disposable container and checks the full conversion log. Rehearsed world files never merge into `main`.

### Unified Tracked Operations

The `operations` module provides the shared long-running task model:

- Tables: `operations` and `operation_steps`.
- Services: `OperationService`, `OperationExecutor`, and a startup recovery reconciler.
- WebSocket projection streams step/log state into the frontend `OperationDrawer` and `OperationStepper`.
- Tracked Refresh/Rollback operations verify local CAS/LEC state, expose ordered steps, and accept `run_health_gate` (default `true`).
- Change Version and modpack installs run as tracked operations. Live Change Version exposes six stages, with `BACKUP_AND_MERGE` before file staging; branch-only upgrades use a shorter path.
- The subsystem tracks cancellation requests, retry, idempotency, and startup reconciliation. A `202` or WebSocket progress message is not a terminal outcome; query operation details over REST.

### Monitoring & Persistent RCON

Two independent metric pipelines run side by side:

- **Container / host resource metrics (CPU, RAM, network, block I/O):** Docker container stats → `psutil` fallback → safe defaults.
- **Game metrics (TPS, player count):** `PersistentRCONClient` (reused session) → safe defaults.

`PersistentRCONClient` is shared by monitoring and the Docker provider, avoiding a connect/disconnect cycle on every collection tick. The `/metrics` endpoint exposes Prometheus metrics. Connection state is process-local; the single-worker deployment is the supported model.

### Two-Tier Backups

- **Tier 1** — fast snapshots for routine rollback.
- **Tier 2** — portable archives with chunked AES-256-GCM envelope encryption by default; encryption is required for archives containing Class C data or stored in S3.
- **Pinned safety locks** — prevent deletion of backups protecting an active upgrade/rollback.

See [Master Key and Recovery](../DEPLOYMENT.md#master-key-and-recovery) for platform-specific key setup and [Security](SECURITY.md#data-protection) for data-protection details.

### Authentication and Authorization

The panel uses RS256 access tokens, opaque refresh tokens, and four-tier RBAC (`owner`, `admin`, `server_admin`, `viewer`), with scoped server access and per-user permission denials. See [Security](SECURITY.md) for authorization and exposure safeguards, and the [access and first-run matrix](../DEPLOYMENT.md#access-and-first-run-matrix) for deployment behavior.

---

## Frontend Architecture

`frontend/src/` is a React 19 + Vite 5.4 + TypeScript 5.5 SPA.

- **Styling:** TailwindCSS 4 with local UI primitives.
- **Data fetching:** TanStack Query (`services/queryClient.ts`).
- **State:** Zustand stores, including `useUIStore`, `useOperationStore`, `useAuthStore`, and `useWSStore`.
- **Realtime:** `websocket/client.ts`, `websocket/channels.ts`, and `websocket/handler.ts`. `WebSocketManager` derives `ws:` or `wss:` from `window.location.protocol`; the client connects to `/ws`.
- **Shells:** `layouts/AppShell.tsx` and `layouts/ServerShell.tsx`.
- **Feature area:** `server_manager/` contains dashboard, console, files, backups, versioning, settings, wizard, and upgrade components.
- **Operations UI:** `operations/` contains `OperationDrawer`, `OperationStepper`, `OperationLogs`, and failure presentation.
- **UI primitives:** `components/ui/` contains shared button, modal, side-panel, search, toast, loading, and pagination primitives; data tables are feature-local (`FilesTable`, `ServerListTable`).

The semantic token system supports **six skins** (Graphite, Azure, Emerald, Amethyst, Amber, Crimson) in light and dark modes, plus rounded/sharp radius modes. Token correctness is guarded by contrast, skin-neutrality, palette-ratchet, overlay-ratchet, and token-class-existence tests under `src/tokens/`.

See [Frontend Architecture](FRONTEND.md) for component-level detail.

---

## Electron Desktop Wrapper

`desktop/src/` is a thin Electron shell around the same SPA:

- `main.js` — window lifecycle, navigation guards, and launcher-scoped IPC origin lock.
- `preload.js` — narrow, validated IPC bridge.
- `backendManager.js` — local Python backend supervision, health checks, crash recovery, and process-group teardown.
- `connectionsStore.js` — saved remote connections, last connection mode, and Local Panel auto-start preference.
- `launcher.html` / `launcher.js` — Local Panel and Remote VPS chooser, startup/stop controls, and crash recovery.

The desktop app can supervise a backend with `ONX_DEPLOYMENT_PROFILE=local`, or connect to a remote VPS without duplicating frontend code. Privileged IPC invokes have launcher URL checks; the baseline still shares the window, preload, and profile. See [ADR-0018](../decisions/0018-electron-desktop-shell-and-supervision.md).

---

## Data, Migrations & Deployment

### Database

- Default: SQLite via `sqlite+aiosqlite` (`data/onx.db`; Compose uses `/app/data/onx.db`).
- The engine accepts `postgresql+asyncpg` URLs, but PostgreSQL is not an end-to-end deployment option in `v0.1.0`; see [Database Architecture](DATABASE.md).
- ORM: SQLAlchemy 2.0 async with repository adapters.
- Alembic: **55 revisions**; head and fail-closed startup floor are `b1e2100000035` (`backend/app/core/persistence/db_revision.py`).

Python application startup never auto-runs migrations and fails closed below the floor. The shipped `backend/Dockerfile` entrypoint runs `alembic upgrade head` before starting `uvicorn`; this is a deployment-wrapper behavior, not application startup behavior.

See [Database Architecture](DATABASE.md) and [Database Migrations & Compatibility Floor](../DEPLOYMENT.md#database-migrations--compatibility-floor).

### Deployment modes

- **Native installer** — recommended; the Linux VPS install uses systemd with direct host Docker access.
- **Docker Compose with DooD** — the override lets the panel create sibling Minecraft containers. Base Compose alone is UI/API-only.
- **Electron Desktop** — local supervised backend or remote panel client.

Docker assets live at `backend/Dockerfile`, `frontend/Dockerfile`, and root `docker-compose.yml`. Configuration uses `ONX_*` variables with legacy `MCS_*` fallback. See the [access and first-run matrix](../DEPLOYMENT.md#access-and-first-run-matrix) and [Security](SECURITY.md).

---

## Testing & CI Quality Gates

See the [Testing Guide](../testing.md#quality-gates) for the six repository gates and CI jobs, and [Development](../DEVELOPMENT.md) for the local workflow.

---

## Architectural Decision Records

See the [ADR index](../decisions/README.md) for decisions, their status, and links to the full records.

## Accepted v0.1.1 target — pending implementation

See the [public roadmap](../roadmap/v0.1.1.md) for sequencing and exit evidence. The architecture changes are recorded in [ADR-0021: Transactional Recovery](../decisions/0021-transactional-recovery-and-fail-closed-liveness.md) (Waves 0–3), [ADR-0022: Cookie Sessions and WS Tickets](../decisions/0022-cookie-sessions-csrf-and-ws-tickets.md) (Wave 1), and [ADR-0023: HTTPS Ingress and Async Operations](../decisions/0023-https-ingress-private-api-and-async-operations.md) (Waves 0 and 3).

---

## Legacy & Residual Components

- **Removed host runtimes:** `LocalLinuxProvider`/`tmux` and `LocalWindowsProvider` were removed; `DockerProvider` is the sole local runtime ([ADR-0009](../decisions/0009-docker-only-runtime-and-hardening.md)).
- **Removed queue stack:** the unused Arq/Redis queue and `aredis` dependency are gone; `InProcessQueue` is the only task queue ([ADR-0004](../decisions/0004-in-process-task-queue.md)).
- **Removed Promote flow:** `PromoteCommitHandler` was replaced by Clean Export + Live Refresh; atomic write primitives remain ([ADR-0011](../decisions/0011-host-state-isolation-and-journaled-swap.md)).
- **Residual safety code:** `reconcile_orphans` retains legacy `tmux`/`/proc` ownership checks as fail-safe cleanup paths.
- **Dormant standalone plugin SDK:** `backend/plugins/sdk` is a plugin-side stdio JSON-RPC SDK with no host-side runtime bridge. It is distinct from Minecraft plugins.
