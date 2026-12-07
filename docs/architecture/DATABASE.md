# Database Architecture

## Technology

| Component | Choice |
|---|---|
| Deployment database | SQLite 3 (`aiosqlite`), default `backend/data/onx.db` |
| Cache | None — no Redis cache, pub/sub, or task queue in the running system |
| ORM | SQLAlchemy 2.0 async (repository pattern) |
| Migrations | Alembic (55 revisions, head `b1e2100000035`, floor `b1e2100000035`) |
| Pre-backend reconciler | `backend/app/core/persistence/reconciler.py` — launcher and Electron preflight with SQLite backups and forward migration checks; separate from the application's startup gate |

The runtime uses the SQLite-backed `InProcessQueue` for task persistence and executes handlers in the backend process.

The engine accepts PostgreSQL URLs (`postgresql+asyncpg://...`) and configures a pool of 20 connections with up to 10 overflow connections. That is not end-to-end support: migration `b1e2100000015` uses SQLite-specific SQL, and the cleanup job also has a SQLite-specific Boolean comparison. Use SQLite for a normal v0.1.0 deployment.

For SQLite, `DatabaseEngine` leaves pool sizing to SQLAlchemy and configures WAL, a 30-second busy timeout, and `synchronous=NORMAL`. The engine provides the async session factory used by FastAPI dependencies and repositories.

## Schema Design

Application tables use the database's default namespace. There are no separate audit or reporting schemas.

## Key Tables

### Servers

`servers` — `backend/app/modules/server/infrastructure/models.py`

The central aggregate. Each row represents a single Minecraft server instance with its runtime configuration, deployment target, and state.

| Column | Type | Default | Notes |
|---|---|---|---|
| `id` | `String(36)` PK | — | UUID |
| `name` | `String(255)` | — | |
| `server_type` | `String(32)` | `"vanilla"` | See the [Software Support matrix](ARCHITECTURE.md#software-support). |
| `mode` | `String(16)` | `"simple"` | Non-null; selects Simple or Advanced Mode |
| `owner_id` | `String(36)` FK | `None` | Nullable reference to `users.id`; `ON DELETE SET NULL` |
| `minecraft_version` | `String(16)` | — | |
| `memory_min_mb` | `Integer` | 1024 | |
| `memory_max_mb` | `Integer` | 2048 | |
| `group_id` | `String(64)` | `"default"` | Logical grouping |
| `status` | `String(32)` | `"created"` | See [Server Lifecycle](LIFECYCLE.md). |
| `port` | `Integer` | 25565 | |
| `provisioning_error` | `Text` | `None` | Nullable error summary when status is `provisioning_failed` |
| `provisioning_retryable` | `Boolean` | `False` | True if transient error is auto-retryable |
| `motd`, `max_players`, `gamemode`, `difficulty`, `pvp`, etc. | varied | — | Direct server.properties mapping |
| `provider` | `String(32)` | `""` | New servers use `docker`; legacy provider values may be present on older rows. |
| `location_type` | `String(16)` | `"local"` | ORM default; Docker-created servers explicitly use `"docker"`. |
| `root_path`, `working_directory`, `startup_jar`, `startup_command` | varied | — | Deployment paths |
| `launch_config_json` | `Text` | nullable | Full launch config snapshot |
| `uptime_seconds` | `Float` | 0 | |
| `running_start_time` | `Float` | nullable | Timestamp (epoch float) when server entered running state (`b1e2100000009`) |
| `cpu_cores` | `Integer` | 0 | Max logical processors (0 = unconstrained; `b1e2100000010`) |
| `cpu_affinity` | `String(64)` | `""` | Core affinity string (e.g. "0-3"; `b1e2100000010`) |
| `external_id` | `String(255)` | nullable | Persists the provider runtime handle (such as a Docker container name) when present. There is no active external or cloud deployment use. |
| `missing_since` | `DateTime` | nullable | When server dir was detected missing (two-pass deletion) |

Server config properties (motd, difficulty, etc.) map to `server.properties` fields. The `server_type` column was added in migration `5a50140d37df`; deployment columns in `003`; `launch_config_json` in `fcc7545db19e`; `external_id` in `902b076bfa36`; `missing_since` in `a1b2c3d4e5f6`; `running_start_time` in `b1e2100000009`; `cpu_cores` and `cpu_affinity` in `b1e2100000010`.

`server_lifecycle_leases` — `backend/app/modules/server/infrastructure/models.py`

Serializes concurrent lifecycle operations for each server, including starts, stops, and refreshes.

| Column | Type | Notes |
|---|---|---|
| `server_id` | `String(36)` PK | Scoped to individual server |
| `holder` | `String(128)` | Process/worker identification |
| `owner_token` | `String(64)` | Secret token for lease renewal and safe release |
| `acquired_at` | `DateTime(timezone=True)` | Timestamp acquired |
| `expires_at` | `DateTime(timezone=True)` | Timestamp expiration (heartbeat renewed) |
| `updated_at` | `DateTime(timezone=True)` | Last lease update |

### Backups

`backup_jobs` — `backend/app/modules/backup/infrastructure/models.py`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | UUID |
| `server_id` | `String(36)` | Indexed (no FK constraint in model) |
| `backup_type` | `String(16)` | `full`, `worlds`, `world`, `nether`, `end`, `plugins`, `config` |
| `status` | `String(16)` | pending, running, completed, failed |
| `tier` | `String(16)` | Non-null; defaults to `tier_1` |
| `pinned` | `Boolean` | Non-null; defaults to `false` |
| `size_bytes` | `Integer` | |
| `checksum` | `String(64)` | SHA-256 |
| `storage_path` | `String(512)` | Filesystem or remote path |

`backup_policies` defines per-server policy fields in the schema, but it is reserved: the active schedule API uses `cron_jobs`. That row's `last_run_at` records dispatch, not backup completion. Use the task and backup-job records to distinguish queued work, failed capture and completed artifacts.

### Users & Auth

`users` — `backend/app/modules/auth/infrastructure/models.py`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | UUID |
| `username` | `String(128)` | Unique, indexed, not nullable; defaults from email/display_name/id |
| `email` | `String(255)` | Unique, **nullable** (username-only and local zero-login auth) |
| `password_hash` | `String(512)` | |
| `display_name` | `String(128)` | |
| `is_active` | `Boolean` | Soft disable |
| `last_login_at` | `DateTime` | |
| `denied_permissions` | `JSON` | RBAC v2 per-user capability denials (list, default `[]`) |
| `all_servers_access` | `Boolean` | Grants access to every server (default `false`) |

Supporting tables:

- **`roles`** — RBAC roles with permission text field
- **`user_roles`** — many-to-many join table
- **`api_keys`** — machine credentials; `key_hash` stored as **SHA-256** via `hash_api_key()` (`backend/app/core/security.py`) — unsalted; prefix (`mcs_`) for display
- **`refresh_tokens`** — opaque refresh token tracking; `token_hash` stored as SHA-256; revocable
- **`server_memberships`** — server-scoped RBAC membership (`server_id`, `user_id`, `role`); foreign keys to `servers` and `users`, unique on `(server_id, user_id)`. `servers.owner_id` is a separate source of server assignment. See [Security Architecture](SECURITY.md#role-definitions) for role resolution.
- **`system_state`** — singleton instance row (`id` default `"default"`, `initialized`, `access_mode` `LOCAL`/`GLOBAL`); created by migration `a957791492a7`
- **`invitations`** — invitation tokens: `token_hash` (SHA-256, unique, indexed), `token_prefix` (for display), `creator_id` (FK `users`, SET NULL), `email` (nullable, indexed), `global_role` (default `viewer`), `server_id`/`server_role` (nullable; FK `servers` CASCADE), `server_ids_json` (JSON list of servers, default `[]`), `denied_permissions_json` (JSON list, default `[]`), `all_servers_access` (boolean, default `false`), `status` (`ACTIVE`/`USED`/`REVOKED`/`EXPIRED`, default `ACTIVE`), `max_uses` (default 1), `use_count` (default 0), `expires_at`, `used_at`; created by migration `a957791492a7`, extended for RBAC v2/multi-server invites by `b1e2100000035`

### Event Store

`event_store` — `backend/app/modules/event_store/models.py`

The event repository implements append for hash-chained records, but no runtime path calls it. This reserved table is not the active authentication audit log, the activity feed, or an operation replay ledger.

| Column | Type | Notes |
|---|---|---|
| `id` | `Integer` PK | Auto-increment |
| `event_id` | `String(36)` | Unique, UUID |
| `event_type` | `String(128)` | Indexed |
| `correlation_id` | `String(36)` | Indexed, for traceability |
| `data_json` | `Text` | Full event payload |
| `schema_version` | `Integer` | Default 1 |
| `previous_hash` | `String(64)` | SHA-256 of the preceding row |
| `hash` | `String(64)` | SHA-256 of `(previous_hash + event_id + event_type + data_json + created_at)` |

The event-chain hash is computed as:

```
hash = SHA-256(previous_hash + event_id + event_type + data_json + created_at_iso)
```

The chain can be verified by recomputing hashes. The cleanup job can delete old rows; see [Audit and Event Retention](#audit-and-event-retention).

`dead_letter_events` stores persisted dead-letter entries and replay metadata. The `EventBus` retry queue itself is bounded and in memory.

### Plugin Registry

`plugins` — `backend/app/modules/plugin/infrastructure/models.py`

| Column | Type | Notes |
|---|---|---|
| `id` | `String(36)` PK | |
| `server_id` | `String(36)` | Indexed |
| `name`, `version`, `author` | varied | Manifest fields |
| `dependencies` | `Text` | JSON list of dependent plugin IDs |
| `status` | `String(16)` | installed, enabled, disabled, error |
| `filename` | `String(255)` | On-disk `.jar` filename (filesystem reconciliation key) |
| `source` | `String(16)` | `manual`, `upload`, `detected` (found on disk), or `modrinth` (marketplace) |
| `external_project_id`, `external_version_id`, `external_url`, `checksum` | varied | Modrinth provenance for marketplace-installed plugins |
| `pending_deletion` | `Boolean` | Deferred deletion — file removed on next server start/restart |

> The `filename`/`source`/`pending_deletion` and Modrinth-provenance columns were
> added by migrations `3a42d373bb05` and `c4d5e6f7a8b9` (plugin
> filesystem tracking and marketplace work). See [Plugins & Marketplace](plugins-and-marketplace.md).

### Monitoring

`metric_points` — `backend/app/modules/monitoring/infrastructure/models.py`

Time-series data for server performance: `tps`, `players`, `ram_used_mb`, `cpu_percent`. Indexed by `server_id`. Supports sliding-window chart queries.

`alert_rules` — threshold-based alerting per server per metric: condition (`>`, `<`, `>=`, `<=`), threshold, severity, cooldown. `updated_at` added in migration `a2b2c3d4e5f7`.

### Health

`backend/app/modules/health/infrastructure/models.py` — created by migration `876be46160d4`.

- **`health_status`** — current classification per server (`server_id` PK, `classification`, `previous_classification`, `contributing_factors` JSON text, `trend`, `confidence`, `last_updated`).
- **`health_timeline`** — append-only classification history (`id` autoincrement PK, `server_id` indexed, `previous_status`, `new_status`, `contributing_factors` JSON text, `entry_timestamp` indexed).
- **`health_evidence`** — collected evidence bundles (`id` PK, `server_id` indexed, `latest_log_tail`, `crash_reports`, `provider_diagnostics`, `system_snapshot`, `collection_errors`, `recorded_at`).
- **`health_diagnostics`** — derived diagnostics reports (`id` PK, `server_id` indexed, `evidence_id`, `failure_code`, `confidence`, `summary`, `suggested_action`, `recorded_at`).

### Versioning and Branch Runtimes

`backend/app/modules/versioning/infrastructure/models.py`

Introduced across migrations `b1e2100000013` through `b1e2100000022` to support Git-inspired version control, filesystem worktrees, admission control, operations, and isolated test runs:

- **`server_branches`** — Server branches with lifecycle tracking and protection policies.
  - Columns: `id` (PK), `server_id` (indexed), `name`, `head_commit_id`, `status` (`created`, `active`, `archived`), `is_protected` (bool), `protection_policy` (JSON: `require_test_pass`, `allow_direct_commit`, `allow_force_bypass`, `prevent_deletion`), `created_at`.
  - Unique constraint: `(server_id, name)`.
- **`server_commits`** — Immutable commit snapshots.
  - Columns: `id` (PK), `server_id` (indexed), `branch_id`, `parent_commit_id`, `author_id`, `message`, `manifest_json`, `world_snapshot_id`, `created_at`.
- **`server_commit_parents`** — Commit DAG parent junction table (`b1e2100000015`).
  - Columns: `commit_id` (PK, indexed), `parent_commit_id` (PK, indexed), `parent_index` (int). Supports multi-parent merge commits and graph traversal with cycle detection.
- **`server_tags`** — Immutable symbolic tags (`b1e2100000015`).
  - Columns: `id` (PK), `server_id` (indexed), `name`, `commit_id` (indexed), `created_at`.
  - Unique constraint: `(server_id, name)`.
- **`server_materializations`** — Filesystem worktrees on disk (`b1e2100000016`).
  - Columns: `id` (PK), `server_id` (indexed), `commit_id` (indexed), `root_path`, `status` (`pending`, `ready`, `stale`, `removed`), `mode` (`readonly`, `edit`), `revision`, `path_classification` (JSON), `created_at`.
- **`server_import_reviews`** — Live filesystem changes review aggregate (`b1e2100000016`).
  - Columns: `id` (PK), `server_id` (indexed), `commit_id` (indexed), `parent_commit_id`, `branch_name`, `status` (`pending`, `confirmed`, `dismissed`, `reverted`), `changes` (JSON), `revert_commit_id`, `created_at`, `updated_at`.
- **`server_admission_lease`** — Concurrency & memory admission gate serialization (`b1e2100000017`).
  - Columns: `id` (PK, singleton CheckConstraint `id = 1`), `holder`, `acquired_at`.
- **`server_test_definitions`** — Reusable test run configurations (`b1e2100000018`).
  - Columns: `id` (PK), `server_id` (FK `servers.id`), `name`, `description`, `server_type`, `bot_technology`, `bot_count`, `duration_seconds`, `join_stagger_seconds`, `connect_grace_seconds`, `placement_mode`, `assertion_rules` (JSON), `timeout_seconds`, `created_at`, `updated_at`.
- **`server_runtimes`** — 1:1 container/process execution binding (`b1e2100000018`).
  - Columns: `id` (PK), `server_id` (FK `servers.id`), `commit_id` (FK `server_commits.id`), `materialization_id`, `provider_type`, `container_id`, `pid`, `port`, `status` (`starting`, `running`, `stopped`, `crashed`), `exit_code`, `oom_killed`, `started_at`, `stopped_at`, `created_at`.
- **`server_test_runs`** — Test run executions.
  - Columns: `id` (PK), `server_id` (indexed), `commit_id` (indexed), `node_id`, `status`, `ephemeral_port`, `log_output`, `failure_reason`, `bot_count`, `duration_minutes`, `placement_mode`, `bot_tech`, `reserved_ram_mb`, `reserved_cores`, `runtime_id` (FK `server_runtimes.id`), `test_definition_id` (FK `server_test_definitions.id`), `operation_id` (FK `operations.id`, `b1e2100000022`), `evidence_bundle` (JSON), `artifacts_purged` (bool), `created_at`, `expires_at`.

### Operations Subsystem

`backend/app/modules/operations/infrastructure/models.py`

Introduced in `b1e2100000021` for persistent, multi-step asynchronous operation tracking:

- **`operations`** — Top-level asynchronous operations (e.g. provisioning, test run pipelines).
  - Columns: `id` (PK), `type` (indexed), `target_type`, `target_id`, `actor_id`, `status` (indexed), `idempotency_key`, `current_step_id`, `last_event_seq`, `failure_code`, `error_message`, `cancellation_requested`, `timeout_seconds`, `created_at` (indexed), `started_at`, `finished_at`, `metadata_json`.
  - Indexes / Constraints: `(target_type, target_id)`, unique constraint `(target_type, target_id, idempotency_key)`.
- **`operation_steps`** — Per-step state and progress.
  - Columns: `id` (PK), `operation_id` (FK `operations.id`), `step_id`, `sequence`, `status`, `progress`, `elapsed_ms`, `message_key`, `safe_to_retry`, `context_json`, `started_at`, `completed_at`. Sequence and step ID are each unique within an operation.

These tables record operation and step state; they are not a durable transaction log for files or container actions. Startup marks interrupted active operations failed, including cancellation requests that had not settled. The default `PURGE` policy fails queued rows; `RE_DISPATCH` preserves them but does not itself enqueue or resume execution. Durable leases, reservation and per-operation recovery are pending under [ADR-0023](../decisions/0023-https-ingress-private-api-and-async-operations.md). Filesystem intent and the corresponding repairable DB projection are pending under [ADR-0021](../decisions/0021-transactional-recovery-and-fail-closed-liveness.md).

### Exposure Subsystem

`backend/app/modules/exposure/infrastructure/models.py`

Introduced in `b1e2100000001` through `b1e2100000006`:

- **`host_playit_agent`** — Single-row host agent credential and claim state.
- **`panel_exposure`** — Web panel exposure method (Cloudflare, Playit, port forward).
- **`server_exposure`** — Per-server exposure configuration.
- **`server_exposure_target`** — Forwarding targets mapping local service ports to public tunnels.
- **`server_exposure_grants`** — Server exposure RBAC permissions (`id`, `server_id` FK, `user_id` FK, `can_manage`, `can_view`, unique `(server_id, user_id)`).
- **`server_registered_ports`** — Registered companion ports (`id`, `server_id` FK, `service_type`, `protocol`, `port`, `name`).

### Infrastructure Tables

| Table | Purpose |
|---|---|
| `idempotency_keys` | Deduplication — 24h TTL, stores result JSON |
| `feature_flags` | Migration-defined, unused at runtime; Boolean toggle and percentage rollout |
| `feature_flag_overrides` | Migration-defined, unused at runtime; per-user flag value |
| `circuit_breaker_states` | Migration-defined, unused at runtime; per-circuit state, failure count, timestamps |
| `saga_instances` | Migration-defined, unused at runtime; saga status and progress. The default saga store is in memory. |
| `saga_steps` | Migration-defined, unused at runtime; per-step index, name, status, error |
| `task_queue` | Active SQLite-backed task storage and status tracking for `InProcessQueue`; handlers execute in the backend process, without Redis |
| `cron_jobs` | Active schedule definitions and dispatch timestamps, distinct from `task_queue` and `backup_jobs` outcomes |

## Entity-Relationship Summary

```mermaid
erDiagram
    servers ||--o{ backup_jobs : "backup_jobs"
    servers ||--o{ plugins : "plugins"
    servers ||--o{ metric_points : "metric_points"
    servers ||--o{ alert_rules : "alert_rules"
    servers ||--o{ server_memberships : "server_id + role"
    servers ||--o{ server_branches : "server_branches"
    servers ||--o{ server_commits : "server_commits"
    servers ||--o{ server_tags : "server_tags"
    servers ||--o{ server_materializations : "materializations"
    servers ||--o{ server_import_reviews : "import_reviews"
    servers ||--o{ server_test_definitions : "test_definitions"
    servers ||--o{ server_runtimes : "runtimes"
    servers ||--o{ server_test_runs : "test_runs"
    users ||--o{ api_keys : "api_keys"
    users ||--o{ refresh_tokens : "refresh_tokens"
    users }o--o{ roles : "user_roles"
    users ||--o{ server_memberships : "user_id + role"
    users ||--o{ invitations : "issued invitations"
    servers |o--o{ invitations : "server-scoped (nullable)"
    server_commits ||--o{ server_commit_parents : "parents"
    server_runtimes |o--o{ server_test_runs : "runtime (nullable)"
    server_test_definitions ||--o{ server_test_runs : "defines"
```

## Migration Strategy

Alembic uses an async engine and takes table metadata from `Base.metadata`. The full ordered history lives in [`backend/alembic/versions/`](../../backend/alembic/versions/). See [Database Migrations & Compatibility Floor](../DEPLOYMENT.md#database-migrations--compatibility-floor) for deployment compatibility and [Development](../DEVELOPMENT.md) for authoring migrations.

### Per-release compatibility floor

The application refuses to start against a database whose schema revision is below
the release minimum — **fail closed**, never auto-upgraded.

| Release | Minimum DB revision |
|---------|---------------------|
| `0.1.0` | `b1e2100000035` (current head and floor) |

- **Authoritative source:** `backend/app/core/persistence/db_revision.py`
  (`RELEASE_MINIMUM_DB_REVISION`).
- **Compatibility algorithm:** ancestry walk over the migration graph (each
  revision's `down_revision`). The DB revision is compatible iff the release
  minimum is reachable from it walking `down_revision` — i.e. the minimum is one
  of its ancestors (or the revision *is* the minimum). Revision ids are graph
  nodes; they are never compared as strings.
- **Allowed:** exact minimum, and any compatible *descendant* revision.
- **Rejected (startup aborts):** missing `alembic_version` table/row, unknown
  revision, revision behind the minimum, multiple/hostile branch revisions.
- **No auto-migration in the application:** the startup check never runs Alembic.
  The launcher and Electron run the pre-backend reconciler; `install.sh` and the
  shipped backend Docker entrypoint invoke Alembic directly. See [Database Migrations
  & Compatibility Floor](../DEPLOYMENT.md#database-migrations--compatibility-floor).
- **Secret safety:** error messages report the revision ids and the minimum, never
  the database URL or credentials.

## Audit and Event Retention

- `audit_log` stores hash-chained authentication audit entries, such as successful logins. HTTP mutation middleware logs request summaries through application logging, rather than writing every request to `audit_log`.
- `event_store` is the separate event persistence table. The `UnitOfWork` publishes to `EventBus` after commit; it does not automatically write domain events to this table.
- The daily cleanup job defaults to deleting rows older than 30 days from both tables. If pruning removes the audit chain's original prefix but leaves newer entries, the default audit `verify_chain()` fails: it starts from a zero hash, while the first retained entry still points to its deleted predecessor. Hash chaining is not an immutability guarantee, and neither table is partitioned by month.

## Query Patterns

### Base Repository

Repositories expose domain-specific persistence operations over an async session. Models and adapters live in each module's infrastructure layer.

### Unit of Work

Command handlers commonly use a `UnitOfWork` (`backend/app/core/persistence/unit_of_work.py`) to scope a session and transaction. Handlers build repositories around `uow.session`, collect events with `uow.add_event(...)`, and can register filesystem cleanup for rollback.

The UoW collects domain events during the transaction and publishes them to `EventBus` after a successful commit.

### Connection Management

```python
# FastAPI dependency injection
async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async for session in database.get_session():
        yield session
```

Set the connection URL through `AppSettings.database_url`. Use SQLite in `v0.1.0`; see the [engine and migration limits](#technology) for PostgreSQL.

## Migration Guide

### Connection

The application reads `ONX_DATABASE_URL` (or legacy `MCS_DATABASE_URL`) through `AppSettings`; its built-in default is `sqlite+aiosqlite:///data/onx.db`. Separately, Alembic uses the same environment variables and falls back to `sqlalchemy.url` in `backend/alembic.ini`. Relative SQLite paths are resolved against the backend directory. Use the same database URL for migrations and the application. Avoid sharing Alembic output containing the configured database URL.

See [Database Migrations & Compatibility Floor](../DEPLOYMENT.md#database-migrations--compatibility-floor) for deployment-specific migration steps and [Development](../DEVELOPMENT.md) for local setup.

When the target SQLite file is missing or empty, the engine checks for a nonempty legacy `mcs.db` beside it and one directory up. Copying the file does not upgrade its schema or bypass the startup gate.

## Cross-References

- [Architecture](ARCHITECTURE.md) — system context, CQRS, Event Bus, and module boundaries
- [Development guide](../DEVELOPMENT.md) — setup, migration commands, testing
