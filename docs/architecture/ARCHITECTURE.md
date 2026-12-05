# Architecture Overview

**Version:** `0.1.0` · **Last verified:** `2026-12-05` against code commit `629cf75` · **Scope:** Runtime topology, backend modules, frontend, desktop shell, deployment, and quality gates.

Cross-references: [Database](DATABASE.md) · [Security](SECURITY.md) · [Frontend](FRONTEND.md) · [API](../API.md) · [Deployment](../DEPLOYMENT.md) · [Development](../DEVELOPMENT.md) · [ADR index](../decisions/README.md) · [Current state](../current-state.md)

`v0.1.0` is a single-process FastAPI application for managing Docker-hosted Minecraft servers, with a React SPA and an Electron shell. The route contract covers **219 routes**: **218 HTTP** routes and one WebSocket route (`/ws`). [`scripts/check-route-contract`](../../scripts/check-route-contract) verifies every live route against [`contracts/permissions.yaml`](../../contracts/permissions.yaml).

---

## System Context

```mermaid
flowchart TB
    B["Browser SPA<br/>React + Vite"]
    E["Electron Desktop App<br/>local backend or remote mode"]

    subgraph FastAPI["FastAPI Backend (single async worker · uvicorn --loop asyncio)"]
        API["FastAPI app<br/>HTTP REST + /ws"]
        BUS["CommandBus / QueryBus / EventBus<br/>InProcessQueue + APScheduler"]
    end

    DB["SQLite default<br/>PostgreSQL optional"]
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

Clients use HTTP for the REST API and WebSocket for `/ws`. Direct local access uses `http://` and `ws://`; deployments behind a TLS-terminating reverse proxy or tunnel expose the same endpoints as `https://` and `wss://`. The backend binds `127.0.0.1:8000` by default. The Compose frontend Nginx listens on port 80 and forwards `/api/`, `/ws`, and `/health`; TLS is terminated externally.

SQLite is the default and Compose database (`sqlite+aiosqlite`). PostgreSQL is supported through `asyncpg` when explicitly configured. Minecraft execution is Docker-only: `DockerProvider` launches hardened containers, and no host `tmux` or Win32 server provider is active. Background work runs through `InProcessQueue` and APScheduler in the same async worker.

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
│   ├── event_store/            # Flat support: append-only event persistence
│   ├── shared/                 # Flat support: shared domain primitives
│   └── storage/                # Flat support: local/S3 storage adapters
├── services/
│   └── backup_orchestrator.py  # Cross-module backup orchestration
├── tasks/                      # InProcessQueue, scheduler, task definitions
└── websocket/                  # Endpoint, manager, dispatcher, auth, serializers
```

The 20 router modules are `activity`, `auth`, `backups`, `conversion`, `exposure`, `files`, `health`, `invites`, `marketplace`, `modpacks_upgrades`, `monitoring`, `operations`, `plugins`, `schedules`, `servers`, `settings`, `setup`, `software`, `users`, and `versioning`.

`main.py` registers **23 routers**: 22 from those 20 modules plus `/ws` from `websocket/endpoint.py`. Eighteen modules expose one `router`; `versioning.py` exposes `router` and `github_webhook_router`; `modpacks_upgrades.py` exposes `server_p55_router` and `lec_router`. The app also declares `/health`, `/metrics`, and `/.well-known/jwks.json` directly.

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

All mutations run inside `UnitOfWork`. Domain events are collected during the transaction and published only after a successful commit. On rollback, no events are published.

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

`ResourceBudgetService` performs profile-aware host RAM/CPU admission (local desktop vs VPS server), preventing overcommit before a container starts.

`FilesystemReconciliationService` treats the filesystem as the source of truth and runs the pipeline methods `_scan_filesystem`, `_build_plan`, and `_execute_plan`. It supports dry-run planning, identity repair, write-ahead identity writes, and startup/refresh reconciliation.

Runtime reconciliation covers server state, orphan safety checks, and stale branch runtimes. `reconcile_stale_branch_runtimes` checks Docker liveness before clearing or repairing branch-runtime rows, so dead containers do not leave ghost runtimes behind. Legacy `tmux`/`/proc` orphan checks remain as fail-safe cleanup paths even though host process providers were removed.

---

## Domain Subsystems

### Simple vs. Advanced Modes & Git Versioning

`ServerMode.SIMPLE` supports Git-free server operation. `ServerMode.ADVANCED` provides Git-backed declarative server engineering. The Advanced gate is POSIX-only in `v0.1.0`; Windows remains Simple-only and fail-closed. `main` is protected; environment promotion uses Clean Export plus Live Refresh instead of in-place mutation of live files.

Key capabilities:

- Native Git repositories and worktrees under host-state.
- Clean Export builds a deterministic staged `/data` tree with `.onx-complete.json`.
- Journaled atomic swap (`renameat2(RENAME_EXCHANGE)` or journaled `live → live.prev` / `staging → live`) with startup recovery.
- Triad rollback across Class A+B files, Class-C snapshots, and Class-E paths, using the pinned pre-upgrade backup when Class-E restoration is required; the health gate can trigger rollback automatically.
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

### Modpacks, Marketplace & Change Version

Marketplace capabilities enforce a strict Plugins vs. Mods separation:

- `.mrpack` and CurseForge parsers with archive quarantine.
- Modpack installation is gated to modded loaders: `fabric`, `forge`, `neoforge`, and `quilt`. Paper and Purpur are rejected for modpack installation.
- Change Version and the Loader Environment Cache (`lec_store.py` / `lec_builder.py`) support `paper`, `purpur`, `fabric`, `forge`, `neoforge`, and `quilt`.
- CAS secondary hash index and concurrent download support.
- **16 direct** HTTPS download hosts and **20 effective** hosts when the four GitHub-specific hosts are included; every redirect hop is validated.
- Embedded JAR mod icons with a persistent disk cache and no database migration.
- Hash-only Modrinth compatibility matrix with transitive dependency BFS.
- NBT `level.dat` `DataVersion` verification.

The upgrade health gate is a **5-check** evaluator:

1. Startup-log readiness.
2. Pure-Python local Server List Ping (SLP).
3. RCON `save-all flush`.
4. World `level.dat` NBT `DataVersion` plus optional dimension smoke.
5. Optional external network reachability (warning-only when checks 1–4 pass).

### Unified Tracked Operations

The `operations` module provides the shared long-running task model:

- Tables: `operations` and `operation_steps`.
- Services: `OperationService`, `OperationExecutor`, and a startup recovery reconciler.
- WebSocket projection streams step/log state into the frontend `OperationDrawer` and `OperationStepper`.
- Tracked Refresh/Rollback operations verify local CAS/LEC state, expose ordered steps, and accept `run_health_gate` (default `true`).
- Cancellation, retry, idempotency, and terminal-state recovery are handled by the operations subsystem.

### Monitoring & Persistent RCON

Two independent metric pipelines run side by side:

- **Container / host resource metrics (CPU, RAM, network, block I/O):** Docker container stats → `psutil` fallback → safe defaults.
- **Game metrics (TPS, player count):** `PersistentRCONClient` (reused session) → safe defaults.

`PersistentRCONClient` is shared by monitoring and the Docker provider, avoiding a connect/disconnect cycle on every collection tick. The `/metrics` endpoint exposes Prometheus metrics. Connection state is process-local; the single-worker deployment is the supported model.

### Two-Tier Encrypted Backups

- **Tier 1** — fast snapshots for routine rollback.
- **Tier 2** — chunked AES-256-GCM envelope-encrypted archives with wrapped DEKs.
- **Pinned safety locks** — prevent deletion of backups protecting an active upgrade/rollback.

### Auth, RBAC v2 & Exposure Security

- RS256 JWT access tokens with opaque refresh tokens.
- Argon2id password hashing.
- API keys are SHA-256 hashed. The generator emits the `mcs_` prefix; the verifier accepts `onx_` or `mcs_` tokens.
- Canonical four-tier RBAC: `owner`, `admin`, `server_admin`, `viewer`; legacy `member` and `dev` inputs are normalized by the access policy. Per-user `denied_permissions` and multi-server invites are supported.
- `ONX_DEPLOYMENT_PROFILE` accepts exactly `local` or `vps` and defaults to `vps`:
  - `local` — intended for loopback-bound installs; when the panel is bound strictly to loopback and no password is configured, auth mode is `local_zero_login` and `local-admin` is provisioned automatically.
  - `vps` — remote profile; JWT authentication; first-run setup defaults `access_mode` to invite-only `GLOBAL` on an explicit VPS profile or non-loopback bind.
- The setup `access_mode` is a separate persisted policy: `LOCAL` permits open self-registration (new users receive `viewer`), while `GLOBAL` disables self-registration and requires invitations.
- Fail-closed exposure gate: `PASSWORD_REQUIRED_FOR_EXPOSURE` blocks playit.gg, Cloudflare, UPnP, or `0.0.0.0` exposure when passwordless local mode would otherwise be exposed.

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
- `connectionsStore.js` — local/remote connection switching and last-mode persistence.
- `launcher.html` / `launcher.js` — local/remote chooser and recovery surface.

The desktop app can run a local supervised backend with `ONX_DEPLOYMENT_PROFILE=local`, or connect to a remote VPS panel without duplicating frontend code. Privileged IPC handlers reject non-launcher origins. Desktop packaging and crash-recovery behavior are recorded in ADR-0035 and ADR-0038.

---

## Data, Migrations & Deployment

### Database

- Default: SQLite via `sqlite+aiosqlite` (`data/onx.db`; Compose uses `/app/data/onx.db`).
- Optional: PostgreSQL via `postgresql+asyncpg`.
- ORM: SQLAlchemy 2.0 async with repository adapters.
- Alembic: **55 revisions**; head and fail-closed startup floor are `b1e2100000035` (`backend/app/core/persistence/db_revision.py`).

Python application startup never auto-runs migrations and fails closed below the floor. The shipped `backend/Dockerfile` entrypoint runs `alembic upgrade head` before starting `uvicorn`; this is a deployment-wrapper behavior, not application startup behavior.

See [Database Architecture](DATABASE.md) and [Versioning & Migrations](../VERSIONING.md).

### Deployment modes

- **Electron Desktop** — local supervised backend or remote panel client.
- **Docker Compose with DooD** — `docker-compose.yml` + `docker-compose.dood.yml`; required for the panel to create sibling Minecraft containers on the host daemon. `docker-compose.yml` alone is UI/API-only and cannot start servers.
- **Linux VPS** — native/systemd installation with host Docker access.

Docker assets live at `backend/Dockerfile`, `frontend/Dockerfile`, and root `docker-compose.yml`. Configuration uses `ONX_*` variables with legacy `MCS_*` fallback. See [Deployment](../DEPLOYMENT.md) and [Security](SECURITY.md).

---

## Testing & CI Quality Gates

Run the suites directly:

```bash
# Backend
cd backend && pytest

# Frontend
cd frontend && npm test

# Desktop
npm --prefix desktop test
```

Platform workflows:

- `.github/workflows/ci-linux.yml`
- `.github/workflows/ci-windows.yml`
- `.github/workflows/ci-macos.yml`
- `.github/workflows/ci-docker.yml`
- `.github/workflows/release-desktop.yml` (desktop release packaging)

Repository gates:

- `scripts/check-version-propagation` — `0.1.0`
- `scripts/check-db-revision` — `b1e2100000035`
- `scripts/check-route-contract` — `219/219`
- `scripts/check-ruff-baseline`
- `scripts/check-ps1-bom`
- `scripts/check-stray-db`

CI is the authority for the release gate. Pyright runs locally as advisory analysis. See [Testing](../testing.md) and [Development](../DEVELOPMENT.md).

---

## Architectural Decision Records

Status values use the canonical forms in [`docs/decisions/README.md`](../decisions/README.md); each ADR carries the full decision text.

| ADR | Date | Status | Title |
|---|---|---|---|
| [0001](../decisions/0001-modular-monolith.md) | 2026-07-22 | Accepted | Modular Monolith with Hexagonal Boundaries |
| [0002](../decisions/0002-command-query-event-buses.md) | 2026-07-22 | Accepted | Separate Command, Query, and Event Buses |
| [0003](../decisions/0003-plugin-subprocess-isolation.md) | 2026-07-22 | Accepted (Unimplemented in v0.1.0) | All Plugins Run as Subprocesses |
| [0004](../decisions/0004-websocket-asyncio-lock.md) | 2026-07-22 | Accepted | WebSocket — asyncio.Lock, EventDispatcher, Channel Permissions, Cache Callbacks |
| [0005](../decisions/0005-jwt-rs256-auth.md) | 2026-07-22 | Accepted | JWT RS256 Authentication — Refresh Tokens, Audit Chain, Permissions, Timestamps |
| [0006](../decisions/0006-task-queue-dual-impl.md) | 2026-07-23 | Partially Superseded | Task Queue — Dual Implementation, Event Store Chain, DLQ, Metrics Retention |
| [0007](../decisions/0007-core-persistence-rename.md) | 2026-07-27 | Accepted | Rename app/storage/ to app/core/persistence/ |
| [0008](../decisions/0008-env-var-sandbox-isolation.md) | 2026-07-27 | Accepted | Environment-Variable-Driven Sandbox Isolation |
| [0009](../decisions/0009-pydantic-field-validator-for-domain-values.md) | 2026-07-27 | Accepted | Pydantic Field Validators for Domain Value-Object Inputs |
| [0010](../decisions/0010-commit-per-step-discipline.md) | 2026-07-27 | Accepted | Commit-per-Step Discipline for Structural Changes |
| [0011](../decisions/0011-orphan-reconciliation-ownership-verification.md) | 2026-07-30 | Accepted (Amended) | Orphan Reconciliation Ownership Verification |
| [0012](../decisions/0012-same-filesystem-staging-for-atomic-swaps.md) | 2026-08-04 | Accepted | Same-Filesystem Staging for Atomic File Swaps |
| [0013](../decisions/0013-domain-model-first-for-stage-a-entities.md) | 2026-09-17 | Accepted | Domain-Model-First for Stage A Entities (Revision, Materialization, PersistentDataset) |
| [0014](../decisions/0014-shared-commit-dag-migration-and-branch-lifecycle.md) | 2026-09-17 | Accepted | Shared Commit DAG Migration Strategy and Branch Lifecycle State Machine |
| [0015](../decisions/0015-runtime-entity-and-server-provider-relationship.md) | 2026-09-17 | Superseded by ADR-0025 | Runtime Domain Entity and ServerProvider Infrastructure Relationship |
| [0016](../decisions/0016-persistent-dataset-boundary-and-isolation.md) | 2026-09-17 | Accepted | PersistentDataset Boundary and Non-Mutation Isolation |
| [0017](../decisions/0017-branch-head-cas.md) | 2026-10-20 | Accepted (Implemented) | Branch-Head Compare-and-Swap (CAS) for Versioning |
| [0018](../decisions/0018-promote-atomicity-stop-guard.md) | 2026-10-20 | Superseded (in part) | Atomic Promote Config Writes and Durability (F1-2a) |
| [0019](../decisions/0019-dynamic-backend-port.md) | 2026-10-20 | Accepted (Implemented) | Dynamic Backend Port Selection with Active-Port Reuse |
| [0020](../decisions/0020-installer-python-312-pin.md) | 2026-11-02 | Accepted | Installer and launcher pin Python to exactly 3.12 |
| [0021](../decisions/0021-frontend-ux-ia-overhaul-token-system.md) | 2026-11-04 | Accepted | Frontend UX/IA Overhaul and Design Token System |
| [0022](../decisions/0022-brand-tokens-and-favicon.md) | — | Accepted (Amended) | Brand Tokens and Favicon Architecture |
| [0023](../decisions/0023-corner-style-setting.md) | — | Accepted | Corner Style Setting and Radius Token Architecture |
| [0024](../decisions/0024-agpl-3-0-only-license.md) | 2026-11-30 | Accepted (Implemented) | License Migration to GNU AGPL-3.0-only |
| [0025](../decisions/0025-docker-only-runtime-and-container-hardening.md) | 2026-11-20 | Accepted (Implemented) | Docker-Only Server Runtime & Uniform Container Hardening |
| [0026](../decisions/0026-simple-vs-advanced-mode-and-posix-gate.md) | 2026-11-20 | Accepted (Implemented) | Simple vs. Advanced Server Modes & POSIX-Only Advanced Gate |
| [0027](../decisions/0027-allowlist-v23-host-state-and-journaled-swap.md) | 2026-11-18 | Accepted (Implemented) | Authoritative Host-State Layout, Allow-list v2.3 & Journaled Refresh/Rollback |
| [0028](../decisions/0028-rbac-v2-four-tier-model-and-denied-overrides.md) | 2026-11-26 | Accepted (Implemented) | RBAC v2 4-Tier Role Model, `denied_permissions` & Multi-Server Invites |
| [0029](../decisions/0029-local-zero-login-and-fail-closed-exposure-gate.md) | 2026-11-23 | Accepted (Implemented) | Loopback `local` Zero-Login Mode with Fail-Closed Exposure Gating |
| [0030](../decisions/0030-modpack-cas-index-and-clean-replacement.md) | 2026-12-02 | Accepted (Implemented) | Modrinth/CurseForge Modpack CAS Secondary Hash Index, Lenient JSONC & Clean Replacement |
| [0031](../decisions/0031-offline-first-mod-icons-zero-migration.md) | 2026-12-02 | Accepted (Implemented) | Offline-First Embedded JAR Mod Icons & Persistent Disk Cache (Zero DB Migrations) |
| [0032](../decisions/0032-pure-python-slp-health-gate-and-portable-sandboxes.md) | 2026-11-26 | Accepted (Implemented) | Pure-Python SLP 5-Check Health Gate & Standard-FS Sandboxes |
| [0033](../decisions/0033-capability-locked-marketplace-and-operator-terminology.md) | 2026-12-01 | Accepted (Implemented) | Strict Plugins/Mods Marketplace Separation, Version Ranking & Operator UX Naming |
| [0034](../decisions/0034-two-tier-encrypted-backups-and-pinned-protection.md) | 2026-11-21 | Accepted (Implemented) | Two-Tier Backups, AES-256-GCM Envelope Encryption & Pinned Safety Locks |
| [0035](../decisions/0035-electron-desktop-ipc-origin-lock-and-supervision.md) | 2026-11-23 | Accepted (Implemented) | Thin Electron Desktop Wrapper, IPC Origin Locking & Process-Group Teardown |
| [0036](../decisions/0036-portable-installer-runtimes-and-unified-ci-gates.md) | 2026-11-30 | Accepted (Implemented) | Portable Installer Runtimes (`uv`/Node 22/`cloudflared`) & 4 Unified CI Gates |
| [0037](../decisions/0037-persistent-console-rcon-and-local-ws-auth-context.md) | 2026-12-02 | Accepted (Implemented) | Persistent Console RCON Reuse & Local Zero-Login WebSocket Auth Context |
| [0038](../decisions/0038-asyncio-loop-for-uvicorn-and-electron-backend-crash-recovery.md) | 2026-12-02 | Accepted (Implemented) | `uvicorn --loop asyncio`, Electron Backend Crash Recovery & Playit Disable Hygiene |

---

## Legacy & Residual Components

- **Removed host runtimes:** `LocalLinuxProvider`/`tmux` and `LocalWindowsProvider` were removed; `DockerProvider` is the sole local runtime (ADR-0025).
- **Removed queue stack:** the unused Arq/Redis queue and `aredis` dependency are gone; `InProcessQueue` is the only task queue (ADR-0006).
- **Removed Promote flow:** `PromoteCommitHandler` was replaced by Clean Export + Live Refresh; atomic write primitives remain (ADR-0018/ADR-0027).
- **Residual safety code:** `reconcile_orphans` retains legacy `tmux`/`/proc` ownership checks as fail-safe cleanup paths.
- **Standalone plugin SDK:** `backend/plugins/sdk` is a plugin-side stdio JSON-RPC SDK; `v0.1.0` ships no host-side subprocess supervisor or Unix-socket bridge, so ADR-0003 remains accepted but unimplemented.
