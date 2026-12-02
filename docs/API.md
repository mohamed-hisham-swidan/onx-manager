# REST API Reference

**Base URL:** `http://<host>:8000/api/v1`
**Content-Type:** `application/json` (responses and mutating requests)
**Auth:** `Authorization: Bearer <jwt>` or `Authorization: Bearer <api_key>` — see [Authentication](#authentication)

> Cross-references: [Architecture](architecture/ARCHITECTURE.md), [Security](architecture/SECURITY.md), [Frontend](architecture/FRONTEND.md)
>
> This document is maintained against the router code (`backend/app/api/v1/routers/`).
> Verified across the 19 router files (219 live routes via `./scripts/check-route-contract`):
> `activity, auth, backups, exposure, files, health, invites, marketplace, modpacks_upgrades,
> monitoring, operations, plugins, schedules, servers, settings, setup, software, users, versioning`.

---

## Table of Contents

1. [Authentication](#authentication)
2. [Status codes](#status-codes)
3. [Error format](#error-format)
4. [Rate limiting](#rate-limiting)
5. [Conventions](#conventions)
6. [Auth endpoints](#auth-endpoints)
7. [Servers](#servers)
8. [Backups](#backups)
9. [Plugins](#plugins)
10. [Users](#users)
11. [Health](#health)
12. [Monitoring](#monitoring)
13. [Schedules](#schedules)
14. [Settings](#settings)
15. [Software](#software)
16. [Files](#files)
17. [Setup & access mode](#setup--access-mode)
18. [Invites](#invites)
19. [App-level endpoints](#app-level-endpoints)
20. [WebSocket protocol](#websocket-protocol)
21. [Exposure](#exposure)
22. [Versioning & Branch Runtime](#versioning--branch-runtime)
23. [Activity](#activity)
24. [Operations](#operations)

---

## Authentication

Two authentication mechanisms are accepted, both via the same `Authorization` header:

```
Authorization: Bearer <jwt>
Authorization: Bearer <api_key>
```

**JWTs** are RS256-signed (`alg: RS256`, `kid` header). The access token is
short-lived (15 minutes, `exp` in payload); claims include `sub`, `roles`,
`permissions`, and `scope`. Public keys are published at
`GET /.well-known/jwks.json`. The RSA keypair is auto-generated in-process on
first run unless `ONX_JWT_PRIVATE_KEY` / `MCS_JWT_PRIVATE_KEY` (or `_PATH`) are set
(see [Environment Variables](architecture/ARCHITECTURE.md#environment-variables-production)).

**API keys** are long-lived credentials beginning with `onx_` (or legacy `mcs_`). A token that
starts with either prefix is resolved against the stored (hashed) API keys table
instead of being verified as a JWT. API keys carry their own `permissions`
list. They are created via the [auth endpoints](#auth-endpoints) and their
plaintext value is returned **only at creation time**.

### Scope of authentication

Authentication is enforced globally by an `AuthMiddleware` (plus the
`get_current_user` dependency on every router). The following routes are
**public** (no token required):

- `POST /api/v1/auth/login`
- `POST /api/v1/auth/refresh`
- `GET /api/v1/setup/status` (instance initialization state — used by the setup wizard / `SystemStatusGuard`)
- `POST /api/v1/setup/bootstrap` (single-use, first-run Owner creation)
- `POST /api/v1/invites/verify` (pre-registration token validity, token in request body)
- `POST /api/v1/invites/accept` (invite-token-based registration)
- `GET /health`, `/metrics`, `/docs`, `/redoc`, `/openapi.json`, `/.well-known/jwks.json`

`POST /api/v1/users` is **not** unconditionally public: it is rejected
(`403`) while the instance is uninitialized and while access mode is
`GLOBAL` (where registration must go through `POST /api/v1/invites/accept`).
See [Users](#users) and [Setup & access mode](#setup--access-mode).

Every other route requires a valid Bearer token.

<a id="authorization-model"></a>
### Authorization model (verified 2026-08-19, reconciled 2026-11-09)

Authorization is enforced at the route dependency layer in two forms:

1. **Global permissions** — `require_permission(...)` checks the caller's
   token `permissions` claim (with an `admin:full` bypass). Used for
   instance-wide operations: `server:create`, `server:write`, `server:delete`,
   `server:read` (host-wide runtime snapshot), `backup:*`, `plugin:manage`,
   `user:*`, `settings:*`, `global.settings`.
2. **Server-scoped RBAC** — `require_server_permission(...)` reads the
   `server_id` from path/query/body (rejecting conflicting values with `400`),
   verifies the server exists (`404`), and grants access to the server's
   **owner** (via `ServerModel.owner_id`), a **member** whose
   `ServerMembershipModel` role includes the required node, or any caller with
   a global claim (`admin:full`, `global.*`, `global.servers.manage`). Operates
   on dynamic permission nodes such as `server.{id}.view`, `server.{id}.power`,
   `server.{id}.console`, `server.{id}.files`, `server.{id}.settings`.

> The pre-Phase-4 state described in older revisions of this document — most
> routes auth-only, Files API reads/downloads with an open **IDOR gap**, plugin
> enable/disable ungated — is **resolved**. All 7 Files routes are gated on
> `server.{id}.files` (download strictly requires `server.{id}.files`), plugin
> enable/disable gate on `plugin:manage`, settings/schedules/alerts/health
> routes gate on their permissions, and the runtime diagnostics routes gate on
> `server.{id}.view` / `server:read`. The complete route→permission matrix is
> the source of truth in `../contracts/permissions.yaml`.
>
> The full list of enforced routes is maintained in
> [`../contracts/permissions.yaml`](../contracts/permissions.yaml) (v1.6, 155
> effective routes), not duplicated inline here.

### 401 vs 403

| Status | Meaning in this codebase |
|---|---|
| `401 AUTHENTICATION_ERROR` | Missing, malformed, expired, or invalid Bearer token; revoked/expired API key; deactivated account. No request reaches the route. |
| `403 PERMISSION_DENIED` | Caller authenticated but lacks the required permission. Produced by the `require_permission` / `require_server_permission` / `require_owner` dependencies and by access-mode registration blocks. |

---

## Status codes

| Status | Used for |
|---|---|
| `200` | Successful reads and non-creating writes |
| `201` | Resource created (`POST` list endpoints) |
| `204` | Deleted / void (no body) |
| `400` | Bad request (e.g. `POST /servers/scan` on a non-directory) |
| `401` | Authentication failure (see above) |
| `403` | Permission denied — raised by `require_permission` / `require_server_permission` / `require_owner` on all gated endpoints (see the authorization section under Authentication), and by the access-mode registration blocks |
| `404` | Resource not found (e.g. unknown software type) |
| `409` | Conflict (raised from command handlers) |
| `415` | Mutating request without `Content-Type: application/json` |
| `422` | Validation error |
| `429` | Rate limit exceeded |
| `500` / `503` | Internal / infrastructure error |

---

## Error format

All errors (except middleware-level 401/415/429 and the 422 FastAPI
validation handler) are returned by `backend/app/api/errors.py` in the
following shape:

```json
{
  "error": "Server with id 'abc' not found",
  "error_code": "NOT_FOUND",
  "detail": null,
  "timestamp": "2026-08-01T12:34:56.789012+00:00"
}
```

| Field | Type | Description |
|---|---|---|
| `error` | `string` | Human-readable message |
| `error_code` | `string` | Machine-readable code (`SCREAMING_SNAKE_CASE`) |
| `detail` | `object\|null` | Optional structured context |
| `timestamp` | `string` | UTC ISO-8601 timestamp |

Middleware-level responses are abbreviated and omit `timestamp`:

- `401` (middleware): `{"error": "...", "error_code": "AUTHENTICATION_ERROR"}`
- `415`: `{"error": "Content-Type must be application/json or multipart/form-data", "error_code": "VALIDATION_ERROR"}`
- `429` (middleware): `{"error": "Rate limit exceeded", "error_code": "RATE_LIMIT_EXCEEDED", "detail": {"retry_after": 60}}` + `Retry-After` header

Pydantic request-validation failures return FastAPI's default `422` shape
(`{"detail": [...]}`).

### Error codes → HTTP status mapping

| `error_code` | HTTP |
|---|---|
| `NOT_FOUND` | 404 |
| `CONFLICT` | 409 |
| `VALIDATION_ERROR` | 422 |
| `AUTHENTICATION_ERROR` | 401 |
| `PERMISSION_DENIED` | 403 |
| `RATE_LIMIT_EXCEEDED` | 429 |
| `INFRASTRUCTURE_ERROR` | 503 |
| `INTERNAL_ERROR`, `UNEXPECTED_ERROR`, `HANDLER_NOT_FOUND` | 500 |
| anything else | 400 |

The `PERMISSION_DENIED` entry above is wired to a handler in
`backend/app/api/errors.py` and is produced by the `require_permission`,
`require_server_permission`, and `require_owner` dependencies on the enforced
routes described in the [authorization model](#authorization-model)
under Authentication.

Domain error codes produced by command handlers (e.g. `SERVER_NOT_RUNNING`,
`SERVER_NOT_FOUND`, `BACKUP_IN_PROGRESS`, `INVALID_CREDENTIALS`) are returned
in the `error_code` field with the HTTP status from the table above.

---

## Rate limiting

A `RateLimitMiddleware` allows **60 requests per minute per
`client_ip:path`** pair (not per user). The limit is not configurable per
route. On exceeding the limit the middleware returns `429` with a
`Retry-After: 60` header. No `X-RateLimit-*` headers are emitted.

WebSocket message rate limiting is separate (see [WebSocket protocol](#websocket-protocol)).

---

## Conventions

- **No response envelope.** Endpoints return the raw object, array, or dict —
  there is no `data`/`pagination` wrapper.
- **No pagination.** List endpoints are not paginated; some accept filter or
  `limit` query parameters (documented per endpoint).
- **Resource IDs** are UUID-style strings generated server-side; clients
  reference them via path parameters.
- **Timestamps** are ISO-8601.
- Mutating commands return the command handler's result dict via
  `check_command_result()` — on failure the handler error is raised as an
  HTTP error with the mapped status. A successful mutating response is
  typically `{"success": true, ...}` plus command-specific fields.

---

## Auth endpoints

All routes under `POST /api/v1/auth/*` except `login`/`refresh` require a Bearer token.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/auth/login` | Public | `LoginRequest` | `200 LoginResponse` | Email + password → token pair |
| `POST` | `/api/v1/auth/refresh` | Public | `RefreshTokenRequest` | `200 LoginResponse` | Refresh token → new pair |
| `POST` | `/api/v1/auth/logout` | Bearer | `LogoutRequest` (optional) | `200 dict` | Revokes refresh token |
| `GET` | `/api/v1/auth/me` | Bearer | — | `200 dict` | Current user info; `404` if not found |
| `GET` | `/api/v1/auth/api-keys` | Bearer (auth-only) | — | `200 list[ApiKeyResponse]` | Active keys for the current user (`key` is `null`); auth-only — part of the documented residual auth-only reads (see Security architecture) |
| `POST` | `/api/v1/auth/api-keys` | `user:write` | `ApiKeyCreateRequest` | `201 ApiKeyResponse` | **Plaintext `key` returned only here** |
| `DELETE` | `/api/v1/auth/api-keys/{api_key_id}` | `user:write` | — | `204` | Revokes an API key |

### Request / response schemas

`LoginRequest`: `email` (valid email), `password` (min 1 char).

`LoginResponse`:
```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 900
}
```

`RefreshTokenRequest`: `refresh_token` (string).

`LogoutRequest`: `refresh_token` (string, default `""`).

`ApiKeyCreateRequest`: `name` (required, min 1), `permissions` (list of
permission strings, default `[]`).

`ApiKeyResponse`:
```json
{
  "api_key_id": "uuid",
  "name": "CI/CD Pipeline",
  "prefix": "mcs_xxxx",
  "key": null,
  "permissions": ["server:read", "backup:read"],
  "expires_at": null,
  "is_revoked": false,
  "created_at": "2026-08-01T12:00:00"
}
```

---

## Servers

Prefix `/api/v1/servers`. All routes require a Bearer token. Routes touching a
specific server enforce server-scoped RBAC via `require_server_permission(...)`
(owner / member-with-role / global claim); these operate on the dynamic
`server.{id}.*` permission nodes.

| Method | Path | Auth | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/available-port` | Bearer | — | — | `200 dict` | Returns `{"port": <int>}` — first free port ≥ 25565 |
| `GET` | `/api/v1/servers` | Bearer | — | `status`, `group_id`, `name_search`, `minecraft_version` | `200 list[ServerResponse]` | Filterable list; no pagination |
| `POST` | `/api/v1/servers` | `server:create` | `ServerCreateRequest` | — | `201 dict` | Creates a server; the creator becomes `owner_id` |
| `POST` | `/api/v1/servers/scan` | `server:write` | `ScanDirectoryRequest` | — | `200 ScanResult` | Scans an uploaded staging directory by import_id; `400`/`404` on invalid/missing import |
| `POST` | `/api/v1/servers/import` | `server:write` | `ImportServerRequest` | — | `201 dict` | Finalizes server import from an uploaded staging directory by import_id |
| `POST` | `/api/v1/servers/import/upload` | `server:write` | `multipart/form-data` (`file`: `.zip`) | — | `200 ScanResult` | Uploads a server `.zip` archive, extracts to staging, and scans configuration |
| `GET` | `/api/v1/servers/{server_id}` | Bearer | — | — | `200 ServerDetailResponse` | Full server detail (auth-only; no permission node) |
| `PATCH` | `/api/v1/servers/{server_id}` | `server:write` | `ServerUpdateRequest` | — | `200 dict` | Update properties/memory |
| `DELETE` | `/api/v1/servers/{server_id}` | `server:delete` | — | — | `204` | Delete server |
| `POST` | `/api/v1/servers/{server_id}/start` | `server.{id}.power` | — | — | `200 dict` | Start the server |
| `POST` | `/api/v1/servers/{server_id}/stop` | `server.{id}.power` | `ServerActionRequest` | — | `200 dict` | Stop; body `reason` (default `""`) |
| `POST` | `/api/v1/servers/{server_id}/restart` | `server.{id}.power` | — | — | `200 dict` | Restart |
| `POST` | `/api/v1/servers/{server_id}/retry-provisioning` | `server.{id}.write` | — | — | `200 dict` | Retry failed server provisioning |
| `GET` | `/api/v1/servers/{server_id}/console` | `server.{id}.view` | — | `tail` (default `100`, 1–10000) | `200 ConsoleResponse` | Recent console lines |
| `GET` | `/api/v1/servers/{server_id}/crash-reports` | `server.{id}.view` | — | `limit` (default `5`, 1–50) | `200 list[CrashReportSummaryResponse]` | Parsed server crash reports with blamed mod/stack snippet |
| `POST` | `/api/v1/servers/{server_id}/command` | `server.{id}.console` | `CommandRequest` | — | `200 dict` | Sends a console command (`SERVER_NOT_RUNNING` if not running) |
| `GET` | `/api/v1/servers/{server_id}/runtime` | `server.{id}.view` | — | — | `200 RuntimeDiagnosticsResponse` | Live runtime diagnostics |
| `GET` | `/api/v1/servers/runtime/ownership` | `server:read` (global) | — | — | `200 RuntimeOwnershipResponse` | Orphan/conflict snapshot (host-wide PID/tmux data) |
| `POST` | `/api/v1/servers/runtime/ownership/claim` | `server:write` | — | `server_id` (query) | `200 ClaimLocalhostResponse` | Claim localhost ownership for a server |
| `GET` | `/api/v1/servers/{server_id}/runtime/validate` | `server.{id}.view` | — | — | `200 ValidationChainResponse` | Runs the ownership validation chain |
| `POST` | `/api/v1/servers/reconcile` | `server:write` | `ReconcileRequest` (optional body) | — | `200 dict` | Runtime reconciliation + orphan cleanup; `scope` defaults `project_owned` |
| `POST` | `/api/v1/servers/refresh` | `server:write` | — | `dry_run` (bool, default `false`) | `200 ReconciliationResultResponse` | Filesystem reconciliation (DB ↔ disk) |

> Note: static routes (`/available-port`, `/runtime/ownership`,
> `/reconcile`, `/refresh`) and parameterized routes (`/{server_id}`) coexist
> under the same prefix; FastAPI matches by segment count, so
> `/api/v1/servers/runtime/ownership` never collides with
> `/api/v1/servers/{server_id}`.

### Request schemas

`ServerCreateRequest` (all defaults shown):

| Field | Type | Default | Constraints |
|---|---|---|---|
| `name` | string | — | required, 1–128 chars |
| `server_type` | string | `"vanilla"` | |
| `minecraft_version` | string | `"1.20.4"` | regex `^\d+\.\d+(\.\d+)?$` |
| `min_memory_mb` | int | `1024` | ≥ 128 |
| `max_memory_mb` | int | `2048` | ≥ 128 |
| `port` | int | `25565` | 1–65535 |
| `motd` | string | `"A Minecraft Server"` | |
| `max_players` | int | `20` | 1–500 |
| `gamemode` | string | `"survival"` | |
| `difficulty` | string | `"easy"` | |
| `spawn_protection` | int | `16` | ≥ 0 |
| `pvp` | bool | `true` | |
| `enable_command_block` | bool | `false` | |
| `online_mode` | bool | `true` | |
| `whitelist` | bool | `false` | |
| `view_distance` | int | `10` | 2–32 |
| `simulation_distance` | int | `10` | 2–32 |
| `java_args` | list[string] | `null` | |
| `group_id` | string | `"default"` | |
| `install_dir` | string | `null` | |

`ServerUpdateRequest`: `name` (string|null), `properties` (dict, default `{}`), `min_memory_mb`
(int|null), `max_memory_mb` (int|null), `cpu_cores` (int|null), `cpu_affinity` (string|null),
`java_args` (list[string]|null), `startup_timeout_seconds` (int|null, 30–1800).

`ServerActionRequest`: `reason` (string, default `""`).

`CommandRequest`: `command` (string, required, min 1).

`ReconcileRequest`: `scope` (string, default `"project_owned"`, one of
`project_owned`|`system_wide`). `project_owned` only kills processes verified
owned; `system_wide` is the legacy heuristic behavior.

`ScanDirectoryRequest`: `import_id` (string, required, 16 hex chars matching staging import directory).

`ImportServerRequest`: `import_id` (string, required, 16 hex chars), `name` (string, required, 1–128 chars),
`server_type` (string, default `"vanilla"`), `minecraft_version` (string, default `"latest"`),
plus optional configuration overrides matching `ServerCreateRequest`.

### Response schemas

`ServerResponse`:
```json
{
  "server_id": "uuid",
  "name": "Survival World",
  "server_type": "vanilla",
  "minecraft_version": "1.20.4",
  "status": "stopped",
  "group_id": "default",
  "port": 25565,
  "motd": "A Minecraft Server",
  "max_players": 20,
  "gamemode": "survival",
  "difficulty": "easy",
  "created_at": "2026-08-01T12:00:00",
  "updated_at": "2026-08-01T12:00:00",
  "provisioning_error": null,
  "provisioning_retryable": false,
  "startup_timeout_seconds": null
}
```

`ServerDetailResponse` = `ServerResponse` + `min_memory_mb`, `max_memory_mb`,
`java_args` (string), `cpu_cores`, `cpu_affinity`, `raw_properties` (dict), `spawn_protection`, `pvp`, `enable_command_block`,
`online_mode`, `whitelist`, `view_distance`, `simulation_distance`, and the
nullable deployment fields `provider`, `deployment_host`, `deployment_port`,
`deployment_pid`, `location_type`, `location_uri`, `root_path`,
`working_directory`, `startup_jar`, `startup_command`, `primary_world`.

`CrashReportSummaryResponse`: `filename`, `timestamp`, `failure_code`, `blamed_mod`,
`stack_trace_snippet`, `suggested_remediation`, `raw_content`.

`ConsoleResponse`: `{"server_id": "uuid", "lines": ["...", "..."]}`.

`RuntimeDiagnosticsResponse` (subset — all nullable except core fields):
`server_id`, `server_name`, `status`, `alive`, `pid`, `provider`,
`uptime_seconds`, `heartbeat_age_seconds`, `startup_duration_seconds`,
`restart_count`, `failure_code`, `failure_reason`, `last_logs`,
`last_exception`, `last_verification_timestamp`, `supervised`,
`runtime_handle`, `provider_status`, `last_crash_time`, `port`, `port_owner`,
`tmux_session`, `jvm_command`, `owner_conflicts`, `validation_chain`.

`RuntimeOwnershipResponse`: `timestamp`, `active_servers`, `orphan_tmux`,
`orphan_processes`, `stale_db_records`, `conflicts` (each with `reason`,
`detail`, `auto_resolvable`), `localhost_owner`, `total_orphans`.

`ClaimLocalhostResponse`: `success` (bool), `actions` (list[string]),
`conflicts_resolved` (int).

`ValidationChainResponse`: `server_id`, `healthy` (bool), `chain` (list[string]).

`ReconciliationResultResponse`: `imported`, `updated`, `deleted`, `missing`,
`broken`, `unchanged`, `ignored`, `invalid_identity`, `errors`,
`identity_written` (lists of dicts) plus `total_*` counters,
`total_dirs_found`, `total_minecraft_dirs`, `started_at`, `finished_at`,
`duration_ms`, `dry_run`.

---

## Backups

Prefix `/api/v1/backups`. All routes require a Bearer token.

| Method | Path | Auth | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/backups` | Bearer | — | `server_id` (optional filter) | `200 list[BackupResponse]` | |
| `POST` | `/api/v1/backups` | `backup:create` | `CreateBackupRequest` | — | `201 dict` | Starts a backup job |
| `GET` | `/api/v1/backups/{backup_id}` | Bearer | — | — | `200 BackupResponse` | |
| `DELETE` | `/api/v1/backups/{backup_id}` | `backup:delete` | — | — | `204` | |
| `POST` | `/api/v1/backups/{backup_id}/restore` | `backup:restore` | — | — | `200 dict` | Restore from backup (`202` when deferred) |
| `POST` | `/api/v1/backups/{backup_id}/verify` | `backup:read` | — | — | `200 VerifyBackupResponse` | Checksum/size verification |

### Schemas

`CreateBackupRequest`: `server_id` (string, required), `backup_type`
(enum `full`\|`world`\|`plugins`, default `"full"`).

`BackupResponse`:
```json
{
  "backup_id": "uuid",
  "server_id": "uuid",
  "backup_type": "full",
  "status": "completed",
  "size_bytes": 524288000,
  "checksum": "sha256:...",
  "error_message": "",
  "created_at": "2026-08-01T12:00:00",
  "completed_at": null
}
```

`VerifyBackupResponse`: `backup_id`, `valid` (bool), `checksum_valid` (bool),
`size_valid` (bool).

---

## Plugins

Prefix `/api/v1/servers/{server_id}/plugins`. All routes require a Bearer token.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/plugins` | `server.{id}.plugins` or `server.{id}.view` | — | `200 list[PluginResponse]` | **Triggers filesystem reconciliation first** — on-disk `.jar` files become `detected` rows, deleted files are pruned |
| `GET` | `/api/v1/servers/{server_id}/plugins/marketplace/search` | `plugin:manage` + `server.{id}.plugins`/`view` | — | `200 PluginSearchResultsResponse` | Modrinth catalog search (`query`, `limit`, `offset`, `loader` query params) — paginated envelope `{items, total_hits, offset, limit}` (Batch 1, SPEC-PLUGIN-PAGINATION-V3) |
| `GET` | `/api/v1/servers/{server_id}/plugins/marketplace/projects/{project_id}/versions` | `plugin:manage` + `server.{id}.plugins`/`view` | `limit`, `offset` | `200 PluginVersionsResponse` | Versions + best-version selection for the server (with `selected`, `notice`, `notice_kind`); optional `limit`/`offset` slicing, `total` = full count (Batch 1, SPEC-PLUGIN-PAGINATION-V3) |
| `POST` | `/api/v1/servers/{server_id}/plugins/marketplace/install` | `plugin:manage` + `server.{id}.plugins` | `InstallModrinthPluginRequest` | `201 InstallModrinthPluginResponse` | Downloads the `.jar` (SHA-1/SHA-512 verified) into the server's `plugins/` folder |
| `GET` | `/api/v1/servers/{server_id}/plugins/{plugin_id}` | `server.{id}.plugins` or `server.{id}.view` | — | `200 PluginResponse` | Read single plugin details |
| `DELETE` | `/api/v1/servers/{server_id}/plugins/{plugin_id}` | `plugin:manage` + `server.{id}.plugins` | — | `204` | Uninstall — sets `pending_deletion`; file removed on next server start/restart |
| `POST` | `/api/v1/servers/{server_id}/plugins/{plugin_id}/enable` | `plugin:manage` + `server.{id}.plugins` | — | `200 dict` | Enable plugin |
| `POST` | `/api/v1/servers/{server_id}/plugins/{plugin_id}/disable` | `plugin:manage` + `server.{id}.plugins` | — | `200 dict` | Disable plugin |
| `POST` | `/api/v1/servers/{server_id}/plugins/upload` | `plugin:manage` + `server.{id}.plugins` | `multipart/form-data` (`file`) | `201 dict` | Upload local `.jar` plugin/mod directly into server addon directory |
| `POST` | `/api/v1/servers/{server_id}/plugins/toggle` | `plugin:manage` + `server.{id}.plugins` | `ToggleModStateRequest` | `200 dict` | Toggle plugin/mod enabled status |

> **Note:** plugin mutation and marketplace routes require `plugin:manage` combined with
> `server.{id}.plugins`. List and read routes require `server.{id}.plugins` or `server.{id}.view`.
> See `docs/architecture/plugins-and-marketplace.md`.

### Schemas

`ToggleModStateRequest`: `mod_id` (string|null), `plugin_id` (string|null), `enabled` (bool).

`InstallModrinthPluginRequest`: `server_id`, `project_id` (required),
`version_id` (optional), `minecraft_version` (optional).

`InstallModrinthPluginResponse`: `plugin_id`, `version`, `filename`, `source`,
`notice`, `notice_kind`.

`PluginSearchResultResponse`: `project_id`, `slug`, `title`, `description`,
`author`, `project_types`, `downloads`, `follows`, `icon_url`,
`latest_version_id`.

`PluginVersionsResponse`: `project_id`, `versions` (list of `PluginVersionResponse`),
`selected` (nullable `PluginVersionResponse`), `notice`, `notice_kind`.

`PluginVersionResponse`: `version_id`, `project_id`, `name`, `version_number`,
`game_versions`, `loaders`, `files` (list of `PluginFileResponse`),
`dependencies`, `date_published`.

`PluginFileResponse`: `url`, `filename`, `size_bytes`, `sha1`, `sha512`,
`primary`.

`PluginResponse`:
```json
{
  "plugin_id": "uuid",
  "server_id": "uuid",
  "name": "EssentialsX",
  "version": "1.0.0",
  "description": "",
  "author": "",
  "status": "installed",
  "source": "modrinth",
  "filename": "essentialsx.jar",
  "dependencies": [],
  "installed_at": "2026-08-01T12:00:00",
  "updated_at": "2026-08-01T12:00:00"
}
```

---

## Marketplace (server-independent)

Prefix `/api/v1/marketplace`. Global catalog routes — no `server_id` context.
All routes require a Bearer token and gate on `plugin:manage`.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/marketplace/search` | `plugin:manage` | — | `200 PluginSearchResultsResponse` | Modrinth catalog search (`query`, `limit`, `offset`, `project_type`, `loader` query params). Paginated envelope `{items, total_hits, offset, limit}` (Batch 1, SPEC-PLUGIN-PAGINATION-V3). Global search distinct from the server-scoped one (K5, `useMarketplaceSearchGlobal`). |
| `GET` | `/api/v1/marketplace/projects/{project_id}` | `plugin:manage` | — | `200 PluginProjectResponse` | Full project detail (`description`, `body` Markdown, `game_versions`, `loaders`, `client_side`, `server_side`, nullable `wiki_url`/`source_url`). Null-`wiki_url`/`source_url` no longer 500s (SPEC-PLUGIN-DETAIL-TABS-001). |
| `GET` | `/api/v1/marketplace/projects/{project_id}/versions` | `plugin:manage` | `limit`, `offset` | `200 PluginVersionsResponse` | All versions for a project, raw and unsorted, **`selected` always `null`** (no server context, D1/D6). Accepts optional `limit` (default 20, max 50) / `offset` (default 0); `total` = full version count (Decision 6 fetch-all-then-slice). Recommended is computed client-side from the last-used server. Batch 1, SPEC-PLUGIN-PAGINATION-V3. |

> **Note:** the server-scoped marketplace routes (search/versions/install under
> `/api/v1/servers/{server_id}/plugins/marketplace/...`) remain available and
> keep their best-version selection (`selected`, `notice`, `notice_kind`).
> The server-independent `/api/v1/marketplace/...` routes intentionally return
> `selected=null` and empty `notice`/`notice_kind`.

### Schemas

`PluginProjectResponse`: `project_id`, `slug`, `title`, `description`, `body`,
`author`, `project_types`, `downloads`, `follows`, `icon_url`,
`latest_version_id`, `game_versions`, `loaders`, `client_side` (nullable),
`server_side` (nullable), `wiki_url` (nullable), `source_url` (nullable).

`PluginVersionsResponse`: `project_id`, `versions` (list of `PluginVersionResponse`),
`selected` (always `null`), `notice` (empty string), `notice_kind` (empty string).

`PluginVersionResponse`: `version_id`, `project_id`, `name`, `version_number`,
`game_versions`, `loaders`, `files` (list of `PluginFileResponse`),
`dependencies`, `date_published`.

---

## Users

Prefix `/api/v1/users`. Registration semantics depend on instance state and
access mode (see [Setup & access mode](#setup--access-mode)):

- While the instance is **uninitialized**, `POST /api/v1/users` is rejected
  with `403 Forbidden ("Instance uninitialized. Complete setup bootstrap first.")`.
- In **`GLOBAL`** access mode, `POST /api/v1/users` is rejected with
  `403 Forbidden ("Public self-registration is disabled in GLOBAL access
  mode. Use an invitation token to register.")` — registration happens via
  `POST /api/v1/invites/accept`.
- In **`LOCAL`** access mode (default), `POST /api/v1/users` accepts open
  self-registration; the created user gets the default `viewer` role.

All other routes require a Bearer token, and `PATCH`/`DELETE` gate on
`user:write` / `user:delete`.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/users` | Bearer | — | `200 list[UserResponse]` | |
| `POST` | `/api/v1/users` | Public* | `CreateUserRequest` | `201 UserResponse` | Registration — **public only in `LOCAL` mode on an initialized instance** (`403` otherwise) |
| `GET` | `/api/v1/users/{user_id}` | Bearer | — | `200 UserResponse` | `404` if not found |
| `PATCH` | `/api/v1/users/{user_id}` | Bearer (`user:write`) | `UpdateUserRequest` | `200 UserResponse` | |
| `DELETE` | `/api/v1/users/{user_id}` | Bearer (`user:delete`) | — | `204` | |

### Schemas

`CreateUserRequest`: `email` (validated), `password` (min 8 chars),
`display_name` (1–128 chars).

`UpdateUserRequest`: `email` (string\|null), `display_name` (string\|null),
`is_active` (bool\|null). Email validated when present.

`UserResponse`:
```json
{
  "user_id": "uuid",
  "email": "user@example.com",
  "display_name": "Alex",
  "is_active": true,
  "roles": ["admin"],
  "created_at": "2026-08-01T12:00:00",
  "last_login_at": null
}
```

---

## Health

Prefix `/api/v1/health`. All routes require a Bearer token. Only
`POST /evaluate/{server_id}` enforces server-scoped RBAC via
`require_server_permission("server.{id}.view")`; the read routes use
`get_current_user` (auth-only, no permission node).

| Method | Path | Auth | Query params | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/health/status/{server_id}` | Bearer | — | `200 HealthStatusResponse` | `status` is `"unknown"` when no record exists |
| `POST` | `/api/v1/health/evaluate/{server_id}` | `server.{id}.view` | — | `200 dict` | Triggers a health evaluation |
| `GET` | `/api/v1/health/timeline/{server_id}` | Bearer | `limit` (default `100`, 1–10000) | `200 HealthTimelineResponse` | State-change history |
| `GET` | `/api/v1/health/dashboard` | Bearer | — | `200 HealthDashboardResponse` | Aggregated counts + per-server summaries |

### Schemas

`HealthStatusResponse`:
```json
{
  "server_id": "uuid",
  "status": "healthy",
  "previous_status": "warning",
  "contributing_factors": [],
  "trend": "stable",
  "confidence": 0.95,
  "last_updated": "2026-08-01T12:00:00"
}
```

Status values: `healthy`, `warning`, `critical`, `broken`, `unknown`, `pending`.

`HealthTimelineResponse`: `{"entries": [{"server_id", "previous_status",
"new_status", "contributing_factors", "timestamp"}]}`.

`HealthDashboardResponse`: `total_servers`, `healthy`, `warning`, `critical`,
`broken`, `unknown`, `pending` (ints) and `servers` (list of
`{"server_id", "status", "trend", "contributing_factors", "last_updated"}`).

---

## Monitoring

Prefix `/api/v1/monitoring`. All routes require a Bearer token. Per-server
routes enforce server-scoped RBAC via `require_server_permission(...)`.

| Method | Path | Auth | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/monitoring/metrics` | `server.{id}.view` | — | `server_id` (required), `limit` (default `100`, 1–10000) | `200 list[dict]` | Metric points: `tps`, `players`, `ram_used_mb`, `cpu_percent`, `timestamp` |
| `GET` | `/api/v1/monitoring/host-resources` | Bearer | — | — | `200 dict` | Host resource budget: `total_ram_mb`, `os_reserve_ram_mb`, `allocated_ram_mb`, `available_ram_mb`, `total_cpus`, `reserved_cpus`, `allocated_cpus`, `available_cpus`, `profile`, per-server breakdown |
| `POST` | `/api/v1/monitoring/alerts/{server_id}` | `server.{id}.settings` | `CreateAlertRuleRequest` | — | `201 dict` | Create an alert rule — `server_id` path-based |
| `GET` | `/api/v1/monitoring/alerts` | Bearer | — | `server_id` (optional) | `200 list[dict]` | DB-backed alert rules (`SQLAlertRuleRepository`) |
| `DELETE` | `/api/v1/monitoring/alerts/{alert_rule_id}` | `global.settings` | — | — | `204` | Deletes stored alert rule |

`CreateAlertRuleRequest` (defined inline in the router):
`metric_name` (string, required), `condition` (`"gt"` default),
`threshold` (float, required), `severity` (`"warning"` default),
`cooldown_minutes` (int, default `15`, ≥ 1). Note: `server_id` is supplied in the URL path.

---

## Schedules

Prefix `/api/v1/schedules`. Requires a Bearer token; mutating routes gate on
`global.settings`. Schedules are persisted in the database via `CronJobModel` and
registered with APScheduler.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/schedules` | Bearer | — | `200 list[dict]` | List scheduled tasks (`id`, `name`, `cron_expression`, `task_name`, `params`, `enabled`, `last_run_at`, `created_at`) |
| `POST` | `/api/v1/schedules` | `global.settings` | `CreateScheduleRequest` | `201 dict` | Creates a schedule and registers it with the running APScheduler |
| `DELETE` | `/api/v1/schedules/{schedule_id}` | `global.settings` | — | `204` | Deletes schedule from DB and cancels running job in APScheduler |

### Schemas

`CreateScheduleRequest`: `name` (string|null), `cron_expression` (string, default `"0 0 * * *"`),
`task_name` (string, default `"backup"`), `params` (dict, default `{}`), `enabled` (bool, default `true`).

---

## Settings

Prefix `/api/v1/settings`. All routes require a Bearer token.

| Method | Path | Auth | Response | Notes |
|---|---|---|---|---|
| `GET` | `/api/v1/settings` | `settings:read` | `200 dict` | Current live settings and `requires_restart` field list |
| `PATCH` | `/api/v1/settings` | `settings:write` | `200 dict` | Persists updates to `config/settings.yaml`, updates live in-memory store, hot-reloads metrics batcher/scheduler, and returns `{success, message, requires_restart, settings}` |

`GET /api/v1/settings` returns:
```json
{
  "app_name": "onx-manager",
  "version": "0.1.0",
  "debug": false,
  "log_level": "INFO",
  "rate_limit_per_minute": 60,
  "idempotency_ttl_hours": 24,
  "circuit_breaker_max_failures": 5,
  "circuit_breaker_timeout_seconds": 30,
  "event_bus_retry_attempts": 3,
  "saga_timeout_seconds": 300,
  "panel_bind_host": "127.0.0.1",
  "metrics_interval_seconds": 5,
  "server_startup_timeout_seconds": 120,
  "test_boot_timeout_seconds": 60,
  "requires_restart": ["app_name", "debug", "log_level", "panel_bind_host"]
}
```

---

## Software

Prefix `/api/v1/software`. All routes require a Bearer token.

| Method | Path | Auth | Response | Notes |
|---|---|---|---|---|
| `GET` | `/api/v1/software` | Bearer | `200 list[dict]` | Supported software types (`type`, `name`, `description`, `url`, `supports_versions`) |
| `GET` | `/api/v1/software/{software_type}/versions` | Bearer | `200 list[string]` | Fetched versions; `404` for unknown `software_type` |

---

## Files

Prefix `/api/v1/servers/{server_id}/files`. All routes require a Bearer token
**and** server-scoped authorization via `require_server_permission("server.{id}.files")`
(owner, a member with the required role, or a global claim). All operations including
download require `server.{id}.files`.

> **Sensitive-file guard:** Secret configuration files (e.g. `.env`) are denied
> access via `SENSITIVE_FILENAMES` / `_assert_not_sensitive` in `backend/app/api/v1/routers/files.py`.
> Standard game configuration files such as `server.properties` are accessible
> to users granted the `server.{id}.files` permission node for direct file editing and management.

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/files` | `server.{id}.files` | — | `200 list[FileEntryResponse]` | List directory contents (`path` query param, default `""`); 403 on path traversal or sensitive file |
| `GET` | `/api/v1/servers/{server_id}/files/content` | `server.{id}.files` | — | `200 FileContentResponse` | Read text file content (`path` query param required) |
| `PUT` | `/api/v1/servers/{server_id}/files/content` | `server.{id}.files` | `WriteFileContentRequest` | `200 FileContentResponse` | Write text file content (`path` query param required) — uses atomic write |
| `DELETE` | `/api/v1/servers/{server_id}/files` | `server.{id}.files` | — | `204` | Delete file or directory (`path` query param required); cannot delete server root |
| `POST` | `/api/v1/servers/{server_id}/files/upload` | `server.{id}.files` | `multipart/form-data` | `201 FileEntryResponse` | Upload file (`file` form parameter, `path` query param default `""`) |
| `GET` | `/api/v1/servers/{server_id}/files/download` | `server.{id}.files` | — | `200 FileResponse` | Download file as `application/octet-stream` (`path` query param required) |
| `POST` | `/api/v1/servers/{server_id}/files/mkdir` | `server.{id}.files` | — | `201 FileEntryResponse` | Create directory (`path` query param required) |

### Schemas

`FileEntryResponse`:
```json
{
  "name": "server.properties",
  "path": "server.properties",
  "is_dir": false,
  "size": 1024
}
```

`FileContentResponse`:
```json
{
  "path": "server.properties",
  "content": "motd=A Minecraft Server\n...",
  "is_binary": false
}
```

`WriteFileContentRequest`: `content` (string, required).

---

## Setup & access mode

The setup subsystem (`backend/app/api/v1/routers/setup.py`) manages instance
initialization and the access mode. Every fresh deployment starts
**uninitialized** — all protected routes are blocked (except the public
setup/invite/verify/login/health paths) until the Owner is created.

### Endpoints

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/setup/status` | Public | — | `200 SystemStatusResponse` | Includes `initialized`, `access_mode`, `deployment_profile` (`local`/`vps`), `password_configured`, `auth_mode` (`local_zero_login`/`jwt`), `user_count`, `version`, `advanced_mode_enabled` |
| `POST` | `/api/v1/setup/bootstrap` | Public | `BootstrapRequest` | `201 BootstrapResponse` | **Single-use** first-run: creates the Owner user and marks the instance initialized with the chosen access mode. Rejected `409 Conflict` once initialized. |
| `POST` | `/api/v1/setup/credentials` | Bearer / loopback `local` | `ConfigureCredentialsRequest` | `200` | Sets username and password on a `local_zero_login` instance, disabling passwordless auto-login and switching `auth_mode` to `jwt`. |
| `PUT` | `/api/v1/setup/access-mode` | **Owner only** (`require_owner()`) | `AccessModeRequest` | `200 SystemStatusResponse` | Flips `LOCAL` ↔ `GLOBAL`. `admin:full` alone is **not** sufficient — the caller needs the `owner` role or a `global.*` permission claim. Rejected `400` if the instance is not initialized. |

> **Owner authority:** the Owner is the bootstrap-created user who receives
> the `owner` role plus `admin:full` / `global.*` permission claims. Only the
> Owner (or a `global.*`-equipped claim) may change the access mode.

### Registration behavior by access mode

| Access mode | `POST /api/v1/users` self-registration | Invitations | Typical deployment |
|---|---|---|---|
| `LOCAL` (default) | ✅ Public — new users get the `viewer` role | Optional | Single-owner home-lab / LAN |
| `GLOBAL` | ❌ `403` — registration via invite token only (`POST /api/v1/invites/accept`) | Required | VPS / remote multi-user |

The access mode can be changed at any time after bootstrap via
`PUT /api/v1/setup/access-mode`.

### Schemas

`BootstrapRequest`: `username` (recommended; falls back from `email`/`display_name`), `password` (min 8 chars), optional `email`, optional `display_name`, `access_mode` (default `"LOCAL"`).

`ConfigureCredentialsRequest`: `username` (`1`–`128` chars), `password` (min 8 chars), optional `display_name`, optional `email`.

`UpdateAccessModeRequest` (alias `AccessModeRequest`): `access_mode` (`"LOCAL"` or `"GLOBAL"`).

`BootstrapResponse`: `success`, `message`, `user_id`, `access_token`,
`refresh_token`, `token_type`, `expires_in` (900).

`SystemStatusResponse`:
```json
{
  "initialized": true,
  "access_mode": "LOCAL",
  "user_count": 1,
  "version": "0.1.0",
  "advanced_mode_enabled": true,
  "deployment_profile": "local",
  "password_configured": true,
  "auth_mode": "jwt"
}
```

---

## Invites

The invitation system (`backend/app/api/v1/routers/invites.py`) is the
registration path in `GLOBAL` access mode and the role-granting mechanism for
both modes. Invitations are stateful: their lifecycle status is `ACTIVE`,
`USED`, `REVOKED`, or `EXPIRED`. Acceptance atomically creates the user (and,
when the invite carries `server_id`/`server_role`, provisions the
`ServerMembershipModel` row).

| Method | Path | Auth | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/invites` | `user:write` | `CreateInviteRequest` | `201 CreateInviteResponse` | Issue an invitation (can scope a global role and/or a server membership). Handler enforces Owner/Admin privilege checks on requested roles. |
| `GET` | `/api/v1/invites` | `user:write` | — | `200 list[...]` | List invitations (token hash never returned). |
| `DELETE` | `/api/v1/invites/{invite_id}` | `user:write` | — | `204` | Revoke an invitation (`status → REVOKED`). |
| `POST` | `/api/v1/invites/verify` | Public | `VerifyInviteRequest` | `200 VerifyInviteResponse` | Pre-registration token validity check (returns `{valid, email, expires_at}`; no user account is created). |
| `POST` | `/api/v1/invites/accept` | Public | `AcceptInviteRequest` | `201 AcceptInviteResponse` | Redeem the token to register. Rejected for unknown/expired/revoked/used tokens. |

> Invite tokens are stored as **SHA-256 hashes** (`InvitationModel.token_hash`)
> in the `invitations` table; the plaintext token is returned only at creation
> time.

### Schemas

`CreateInviteRequest`: `email` (optional), `global_role` (optional default
`"member"`), `server_id` (optional), `server_role` (optional), `max_uses`
(default `1`), `expires_in_hours` (optional int, default `48`).

`VerifyInviteRequest`: `token` (string, required).

`VerifyInviteResponse`: `valid` (bool), `email` (string|null), `expires_at` (string|null).

`AcceptInviteRequest`: `token`, `email`, `password`, `display_name`.

---

## App-level endpoints

These are defined directly on the app in `backend/app/main.py` and are all public:

| Method | Path | Response | Notes |
|---|---|---|---|
| `GET` | `/health` | `200 dict` | Liveness: `{"status": "ok", "version": "0.1.0", "database": "connected", "uptime_seconds": 0}` |
| `GET` | `/metrics` | `200 text/plain` | Prometheus metrics (`501` if `prometheus_client` not installed) |
| `GET` | `/.well-known/jwks.json` | `200` | JWKS for RS256 public keys |
| `GET` | `/docs`, `/redoc`, `/openapi.json` | — | Swagger UI / ReDoc / OpenAPI schema |

---

## WebSocket protocol

**Endpoint:** `/ws?token=<jwt>`

- The access token is passed as the `token` query parameter (or as the
  first WebSocket subprotocol token). Missing/invalid tokens are rejected
  with a `1008 POLICY_VIOLATION` close frame **before** the connection is
  accepted.
- Messages are **binary JSON** frames (UTF-8 encoded), max **256 KiB**.
- Every message is an object with a `type` field. Channels are
  dot-scoped strings.

### Client → server messages

| `type` | Payload | Description |
|---|---|---|
| `ping` | `{}` | Keepalive; server replies `pong` |
| `subscribe` | `{"channels": ["server:abc", "metrics:*"]}` | Subscribe to up to 50 channels |
| `unsubscribe` | `{"channels": ["metrics:*"]}` | Unsubscribe |
| `refresh_token` | `{"token": "<new-jwt>"}` | Rotate the session token in place |

Unknown message types and invalid payloads produce an `error` message
(`UNKNOWN_TYPE`, `INVALID_PAYLOAD`, `PARSE_ERROR`).

### Server → client messages

| `type` | Payload | Description |
|---|---|---|
| `pong` | `{}` | Reply to `ping` |
| `state` | `{"server_id", "status"}` | Server state change |
| `state_sync` | `{"events": [...]}` | Replayed buffered events on connect |
| `event` | `{"event": {...}}` | Domain event payload |
| `metrics` | `{"server_id", "tps", "players", "ram_mb"}` | Periodic metrics tick |
| `metrics_batch` | `{"server_id", "samples": [...]}` | Batched metrics samples |
| `error` | `{"code", "message"}` | Error (e.g. `CHANNEL_LIMIT`, `INVALID_CHANNEL`, `PERMISSION_DENIED`, `RATE_LIMITED`) |
| `auth_expired` | `{}` | Token expired — client should reconnect with a fresh token |

### Channels

Channel authorization is permission-based at subscribe time
(`backend/app/websocket/authorization.py`). **WebSocket channel delivery is
fully functional (Phase 3 resolved)** — per-channel authorization enforces
**singular** REST permissions with an `admin:full` bypass (fixed in commit
`b98da77`). Frontend `WebSocketManager` handles active channel subscriptions
on route change (commit `d096f75`). `MetricsBridgeHandler` subscribes to
domain events and flushes batched metrics over `metrics:<serverId>` channel
every ~2s (commit `db1889d`).

The channel mapping:

| Channel | Required permission |
|---|---|
| `server:*` | `server:read`, `server:write` |
| `server:{server_id}` | `server:read` |
| `server:{server_id}:console` | `server:read` |
| `backup:*` / `backup:{backup_id}` | `backup:read` |
| `plugin:*` / `plugin:{plugin_id}` | `plugin:read` |
| `monitoring:*` / `monitoring:{server_id}` | `server:read` |
| `metrics:*` / `metrics:{server_id}` | `server:read` |
| `auth:*` | `user:read` |
| `user:{user_id}` | `user:read` |

> Note: channel authorization reads the caller's **global** permission claims
> (the `server:read`, `user:read`, etc. tokens on the account). Server-scoped
> membership does not open a channel on its own; the account's global claims
> gate subscription.

Maximum **50 channel subscriptions** per connection. WebSocket messages are
rate-limited per connection; exceeding the limit yields an `error`
(`RATE_LIMITED`) rather than a close frame. The session token is treated as
valid for 1 hour after connect and must be refreshed via `refresh_token`
before expiry.


---

## Exposure

Public panel and game server network exposure management (Cloudflare Tunnels, Playit.gg agent daemon, and port forwarding). Defined in `backend/app/api/v1/routers/exposure.py`.

### Agent & Global Exposure

#### `GET /api/v1/exposure/agent`
Get status of the host-level exposure daemon (Playit/Cloudflare runner).
- **Auth:** Required (`exposure.credentials.manage`)
- **Response `200 OK`:** `AgentStatusResponse` (`claimed`: bool, `process_status`: str, `desired_agent_running`: bool, `last_health_at`: datetime|null, `claim_active`: bool, `claim_expires_at`: datetime|null)

#### `POST /api/v1/exposure/agent/claim`
Generate a new Playit agent claim link code and URL.
- **Auth:** Required (`require_owner()`)
- **Response `201 Created`:** `ClaimResponse` (`claim_code`, `claim_url`, `expires_at`)

#### `POST /api/v1/exposure/agent/reset`
Reset local agent state and daemon configuration.
- **Auth:** Required (`require_owner()`)
- **Response `200 OK`:** `AgentStatusResponse`

#### `POST /api/v1/exposure/agent/reconcile`
Trigger exposure daemon and tunnel reconciliation.
- **Auth:** Required (`exposure.credentials.manage`)
- **Body:** `ReconcileRequest` (`scope`: `"server"` | `"all"`, default `"server"`)
- **Response `200 OK`:** `dict`

#### `POST /api/v1/exposure/stop-all`
Emergency stop and disable all active exposure tunnels across panel and servers.
- **Auth:** Required (`require_owner()`)
- **Response `200 OK`:** `StopAllResponse` (`disabled_count`: int)

#### `POST /api/v1/exposure/credentials/remove`
Remove stored global Playit agent credentials.
- **Auth:** Required (`require_owner()`)
- **Response `200 OK`:** `dict`

#### `GET /api/v1/exposure/panel`
Get current web panel public exposure configuration and status.
- **Auth:** Required (`require_owner()`)
- **Response `200 OK`:** `PanelExposureResponse` (`method`, `desired_state`, `status`, `public_address`, `tls`, `protocol`, `external_port`, `cloudflare_tunnel_id`, `cloudflare_mode`, `token_configured`, `ephemeral`, `playit_tunnel_id`, `upnp_last_result`, `error_code`, `error_message`, `fix_hint`, `auto_fixed`, `security_advisory`). Raw Cloudflare tokens are never returned; `token_configured` indicates whether an encrypted token is stored. `CGNAT_DETECTED` is surfaced in `error_code` / `upnp_last_result` when UPnP detects a private or RFC6598 WAN IP.

#### `PUT /api/v1/exposure/panel`
Configure or update web panel exposure settings.
- **Auth:** Required (`require_owner()`)
- **Body:** `PanelExposureUpdateRequest` (`method`: `"none"`|`"cloudflare_tunnel"`|`"playit_http"`|`"port_forward"`, `desired_state`: `"ENABLED"`|`"DISABLED"`, `cloudflare_mode`: `"token"`|`"quick"`|null, `cloudflare_token`: str, `hostname`: str, `external_port`: strict int 1..65535|null)
- **Response `200 OK`:** `PanelExposureResponse`

### Server Exposure & Companion Ports

#### `GET /api/v1/servers/{server_id}/exposure`
Get game server network exposure configuration, status, and active targets (branch-scoped when `?branch=` is provided on Advanced servers).
- **Auth:** Required (`server.{id}.exposure.view`)
- **Query:** `branch` (optional string, default `"main"`)
- **Response `200 OK`:** `ServerExposureResponse` (`server_id`, `branch_name`, `branch_runtime_status`, `allocated_game_port`, `allocated_port_set`, `method`, `desired_state`, `aggregate_status`, `error_code`, `error_message`, `cloudflare_tunnel_id`, `has_cloudflare_credentials`, `cloudflare_mode`, `subdomain_prefix`, `base_domain`, `srv_record_enabled`, `srv_record_hint`, `ephemeral`, `upnp_status`, `detected_wan_ip`, `targets`: list[`TargetResponse`])

#### `PUT /api/v1/servers/{server_id}/exposure`
Configure and update game server (or branch) public exposure method.
- **Auth:** Required (`server.{id}.exposure`)
- **Query:** `branch` (optional string, default `"main"`)
- **Body:** `ServerExposureUpdateRequest` (`method`: `"none"`|`"playit"`|`"port_forward"`|`"cloudflare_tcp"`, `desired_state`: `"ENABLED"`|`"DISABLED"`, `cloudflare_mode`: `"quick"`|`"subdomain"`|`"tcp"`|null, `cloudflare_token`: str, `hostname`: str, `subdomain_prefix`: str|null, `base_domain`: str|null, `srv_record_enabled`: bool, `external_port`: int|null, `acknowledged_warning`: bool)
- **Response `200 OK`:** `ServerExposureResponse`

#### `PATCH /api/v1/servers/{server_id}/exposure`
Toggle server or branch exposure desired state (`ENABLED` or `DISABLED`).
- **Auth:** Required (`server.{id}.exposure`)
- **Query:** `branch` (optional string, default `"main"`)
- **Body:** `ServerExposureStateUpdateRequest` (`desired_state`: `"ENABLED"`|`"DISABLED"`, `cloudflare_token`: str, `hostname`: str, `acknowledged_warning`: bool)
- **Response `200 OK`:** `ServerExposureResponse`

#### `DELETE /api/v1/servers/{server_id}/exposure`
Disable and remove public exposure configuration for a server or branch.
- **Auth:** Required (`server.{id}.exposure`)
- **Query:** `branch` (optional string, default `"main"`)
- **Response `204 No Content`**

#### `GET /api/v1/servers/{server_id}/exposure/targets`
List all exposure targets (game, voice, web maps) for a server.
- **Auth:** Required (`server.{id}.exposure.view`)
- **Response `200 OK`:** `list[TargetResponse]` (`id`, `exposure_id`, `protocol`, `service_type`, `local_port`, `public_address`, `status`, `error_code`, `error_message`, `dashboard_url`, `setup_instructions`)

#### `POST /api/v1/servers/{server_id}/exposure/targets`
Create an exposure target for a companion service.
- **Auth:** Required (`server.{id}.exposure`)
- **Body:** `TargetCreateRequest` (`service_type`: `"java"`|`"bedrock"`|`"voice"`|`"bluemap"`, `protocol`: `"tcp"`|`"udp"`|null, `local_port`: int|null, `public_address`: str|null)
- **Response `201 Created`:** `TargetResponse`

#### `PUT /api/v1/servers/{server_id}/exposure/targets/{target_id}`
Update target public address mapping.
- **Auth:** Required (`server.{id}.exposure`)
- **Body:** `TargetUpdateRequest` (`public_address`: str|null)
- **Response `200 OK`:** `TargetResponse`

#### `GET /api/v1/servers/{server_id}/ports`
List registered companion ports for a server.
- **Auth:** Required (`server.{id}.exposure.view`)
- **Response `200 OK`:** `list[RegisteredPortResponse]` (`id`, `server_id`, `service_type`, `protocol`, `port`, `name`, `created_at`, `updated_at`)

#### `POST /api/v1/servers/{server_id}/ports`
Register a companion port (e.g. Bedrock UDP, Voice Chat, BlueMap).
- **Auth:** Required (`server.{id}.exposure`)
- **Body:** `RegisteredPortCreateRequest` (`service_type`: `"bedrock"`|`"voice"`|`"bluemap"`, `protocol`: `"tcp"`|`"udp"`, `port`: int, `name`: str|null)
- **Response `201 Created`:** `RegisteredPortResponse`

#### `DELETE /api/v1/servers/{server_id}/ports/{port_id}`
Delete a registered companion port.
- **Auth:** Required (`server.{id}.exposure`)
- **Response `204 No Content`**

---

## Versioning & Branch Runtime

All versioning endpoints are scoped to a server under `/api/v1/servers/{server_id}/versioning/`.
Permissions required: `server:version:read`, `server:version:commit`, `server:version:branch:protect`, `server:test:configure`, `server:test:execute`, `server:version:promote`.

### Branches & Protection

#### `GET /api/v1/servers/{server_id}/versioning/branches`
List all branches for the server.
- **Auth:** Required (`server:version:read`)
- **Query:** `include_archived` (boolean, default false)
- **Response `200 OK`:** Array of `ServerBranchResponse` objects (`name`, `current_commit_id`, `status`, `is_protected`, `protection_policy`, `created_at`, `updated_at`).

#### `POST /api/v1/servers/{server_id}/versioning/branches`
Create a new branch pointing to an existing commit or revision.
- **Auth:** Required (`server:version:commit`)
- **Body:** `CreateBranchRequest` (`name`: string, `head_commit_id`: string | null)
- **Response `201 Created`:** `ServerBranchResponse`

#### `GET /api/v1/servers/{server_id}/versioning/branches/{name}/history`
Retrieve the commit history log for a specific branch.
- **Auth:** Required (`server:version:read`)
- **Query:** `limit` (int, default 100, 1–500)
- **Response `200 OK`:** Array of `CommitResponse` objects.

#### `POST /api/v1/servers/{server_id}/versioning/branches/{name}/archive`
Archive an active branch.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `ServerBranchResponse` (`status: "archived"`)

#### `POST /api/v1/servers/{server_id}/versioning/branches/{name}/destroy`
Explicitly destroy a stopped branch container, remove its `.onx/branch-exports/<runtime_id>` directory, release its Host Port Set, and reset `container_provisioned` to `false` while preserving Git branch commits.
- **Auth:** Required (`server:test:execute`)
- **Body:** `DestroyBranchRunRequest` (`reason`: optional str)
- **Response `200 OK`:** `DestroyBranchRunResponse` (`server_id`, `branch_name`, `runtime_id`, `destroyed`: bool, `container_provisioned`: false)

### Branch-Scoped Console, Settings & Plugins (`?branch=`)

- **`GET /api/v1/servers/{server_id}/console?branch=<name>` & `POST /api/v1/servers/{server_id}/command?branch=<name>`:** When `branch` is a non-`main` Advanced branch, reads logs from and dispatches RCON commands to that branch's isolated container instead of `main`.
- **`GET /api/v1/servers/{server_id}?branch=<name>` & `PATCH /api/v1/servers/{server_id}?branch=<name>`:** Reads/writes branch-scoped settings (`name`, `motd`, `port`, `max_players`, `server.properties`, `config/onx-runtime.json`) inside the worktree. `PATCH` on `main` queues changes onto a `settings/...` branch (`pending_settings_branch`), automatically merged during `POST /servers/{id}/restart`.
- **`DELETE /api/v1/servers/{server_id}/settings/pending`:** Discards any unmerged `settings/...` pending settings branch for the server (`server.{id}.manage`).
- **`GET/POST/DELETE /api/v1/servers/{server_id}/plugins*?branch=<name>`:** Lists, installs from Modrinth, uploads, toggles, or removes plugins/mods using `ArtifactCas` and the branch worktree's `onx-jars.lock.json`.

#### `GET /api/v1/servers/{server_id}/versioning/branches/{name}/protection`
Get protection status and policy for a branch.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `BranchProtectionResponse` (`branch_name`, `is_protected`, `policy`: `BranchProtectionPolicySchema`)

#### `PUT /api/v1/servers/{server_id}/versioning/branches/{name}/protection`
Configure protection policy on a branch.
- **Auth:** Required (`server:version:branch:protect`)
- **Body:** `BranchProtectionPolicySchema` (`require_test_pass`: bool, `allow_direct_commit`: bool, `allow_force_bypass`: bool, `prevent_deletion`: bool)
- **Response `200 OK`:** `BranchProtectionResponse`

#### `DELETE /api/v1/servers/{server_id}/versioning/branches/{name}/protection`
Remove protection from a branch.
- **Auth:** Required (`server:version:branch:protect`)
- **Response `200 OK`:** `BranchProtectionResponse` (`is_protected: false`)

### Commits, Merges, Diffs & Tags

#### `GET /api/v1/servers/{server_id}/versioning/commits`
List commits in repository.
- **Auth:** Required (`server:version:read`)
- **Query:** `branch_id` (optional string), `limit` (int, default 50, 1–200)
- **Response `200 OK`:** Array of `CommitResponse` (`id`, `server_id`, `branch_id`, `parent_commit_id`, `parent_commit_ids`, `author_id`, `message`, `manifest`, `world_snapshot_id`, `created_at`)

#### `POST /api/v1/servers/{server_id}/versioning/commits`
Create a new commit on a branch.
- **Auth:** Required (`server:version:commit`)
- **Body:** `CreateCommitRequest` (`message`: string, `branch_name`: string default `"main"`, `author_id`: string | null, `force`: bool, `force_reason`: string | null)
- **Response `201 Created`:** `dict` / `CommitResponse`

#### `POST /api/v1/servers/{server_id}/versioning/commits/merge`
Merge two branches or commits.
- **Auth:** Required (`server:version:commit`)
- **Body:** `MergeCommitsRequest` (`target_branch_name`: string, `parent_commit_ids`: list[string], `message`: string, `author_id`: string | null, `manifest`: dict | null)
- **Response `201 Created`:** `CommitResponse`

#### `GET /api/v1/servers/{server_id}/versioning/commits/diff`
Compute file-level diff between two revisions, trees, or commits.
- **Auth:** Required (`server:version:read`)
- **Query:** `from` (string commit ID), `to` (string commit ID)
- **Response `200 OK`:** `DiffResponse` (`from_commit_id`, `to_commit_id`, `has_changes`, `server_type`, `minecraft_version`, `java_args`, `configs`, `env_vars`, `mods`)

#### `GET /api/v1/servers/{server_id}/versioning/tags`
List all tags in the repository.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** Array of `TagResponse` (`id`, `server_id`, `name`, `commit_id`, `created_at`)

#### `POST /api/v1/servers/{server_id}/versioning/tags`
Create an immutable tag pointing to a commit.
- **Auth:** Required (`server:version:commit`)
- **Body:** `CreateTagRequest` (`name`: string, `commit_id`: string)
- **Response `201 Created`:** `TagResponse`

#### `GET /api/v1/servers/{server_id}/versioning/tags/{name}`
Get details of a single tag.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `ServerTagResponse`

### Filesystem Materializations & Worktrees

#### `GET /api/v1/servers/{server_id}/versioning/materializations`
List all active materializations (isolated worktrees on disk) for the server.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** Array of `MaterializationResponse` (`id`, `mode`, `status`, `target_revision`, `directory_path`, `created_at`)

#### `POST /api/v1/servers/{server_id}/versioning/materializations`
Create a new materialization from a revision.
- **Auth:** Required (`server:version:commit`)
- **Body:** `CreateMaterializationRequest` (`revision_type`: "commit" | "branch" | "tag", `revision_value`: string, `mode`: "read_only" | "edit", `label`: string | null)
- **Response `201 Created`:** `MaterializationResponse`

#### `POST /api/v1/servers/{server_id}/versioning/materializations/{mat_id}/edit-mode`
Toggle or transition a materialization into edit mode.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `MaterializationResponse` (`mode: "edit"`)

#### `GET /api/v1/servers/{server_id}/versioning/materializations/{mat_id}/tree`
Get tree / file hierarchy of a materialization.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `MaterializationTreeResponse` (`entries`: array of `TreeEntry`)

#### `GET /api/v1/servers/{server_id}/versioning/materializations/{mat_id}/files`
Read file content from a materialization worktree.
- **Auth:** Required (`server:version:read`)
- **Query:** `path` (string)
- **Response `200 OK`:** `FileContentResponse` (`path`, `content`, `size`, `is_binary`)

#### `PUT /api/v1/servers/{server_id}/versioning/materializations/{mat_id}/files`
Write file content to an edit-mode materialization worktree.
- **Auth:** Required (`server:version:commit`)
- **Body:** `WriteFileRequest` (`path`: string, `content`: string)
- **Response `200 OK`:** `FileOperationResult` (`success: true`)

#### `DELETE /api/v1/servers/{server_id}/versioning/materializations/{mat_id}`
Cleanly remove and delete an isolated worktree directory from disk.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `MaterializationResponse` (`status: "removed"`)

### Import Review & Live Changes

#### `POST /api/v1/servers/{server_id}/versioning/import-review/scan`
Scan working tree against commit baseline to detect uncommitted changes.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `LiveChangesResponse` (`has_uncommitted_changes`: bool, `changed_files`: array, `review_id`: string | null)

#### `POST /api/v1/servers/{server_id}/versioning/import-review/auto-commit`
Automatically commit live uncommitted changes. Fails if target branch is protected.
- **Auth:** Required (`server:version:commit`)
- **Body:** `AutoCommitRequest` (`branch`: string, `message`: string | null)
- **Response `201 Created`:** `CommitResponse`

#### `POST /api/v1/servers/{server_id}/versioning/import-review/{review_id}/confirm`
Confirm and apply pending import review changes to branch.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `ImportReviewActionResponse`

#### `POST /api/v1/servers/{server_id}/versioning/import-review/{review_id}/dismiss`
Dismiss pending import review.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `ImportReviewActionResponse`

#### `POST /api/v1/servers/{server_id}/versioning/import-review/{review_id}/revert`
Revert live filesystem back to clean commit baseline.
- **Auth:** Required (`server:version:commit`)
- **Response `200 OK`:** `ImportReviewActionResponse`

### Test Platform & Verification Drivers

#### `GET /api/v1/servers/{server_id}/versioning/test-definitions`
List reusable test definitions (e.g. startup probe, smoke test, benchmark).
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** Array of `TestDefinitionResponse` (`id`, `name`, `description`, `test_type`, `timeout_seconds`, `config`, `created_at`)

#### `POST /api/v1/servers/{server_id}/versioning/test-definitions`
Create a test definition.
- **Auth:** Required (`server:test:configure`)
- **Body:** `CreateTestDefinitionRequest` (`name`: string, `test_type`: string, `description`: string | null, `timeout_seconds`: int, `config`: dict)
- **Response `201 Created`:** `TestDefinitionResponse`

#### `GET /api/v1/servers/{server_id}/versioning/test-definitions/{id}`
Get a specific test definition.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `TestDefinitionResponse`

#### `PUT /api/v1/servers/{server_id}/versioning/test-definitions/{id}`
Update an existing test definition.
- **Auth:** Required (`server:test:configure`)
- **Body:** `UpdateTestDefinitionRequest`
- **Response `200 OK`:** `TestDefinitionResponse`

#### `DELETE /api/v1/servers/{server_id}/versioning/test-definitions/{id}`
Delete a test definition.
- **Auth:** Required (`server:test:configure`)
- **Response `200 OK`:** `dict` (`{"success": true, ...}`)

#### `GET /api/v1/servers/{server_id}/versioning/tests`
List test runs for the server.
- **Auth:** Required (`server:version:read`)
- **Query:** `limit` (int, default 50)
- **Response `200 OK`:** Array of `TestRunResponse` (`id`, `server_id`, `branch_name`, `commit_id`, `status`, `runtime_id`, `created_at`, `completed_at`)

#### `POST /api/v1/servers/{server_id}/versioning/tests`
Trigger an isolated test run under admission control.
- **Auth:** Required (`server:test:execute`)
- **Body:** `RunIsolatedTestRequest` (`commit_id`: string | null, `bot_count`: int | null, `duration_minutes`: int | null, `placement_mode`: string | null, `bot_tech`: string | null, `test_definition_id`: string | null)
- **Response `202 Accepted`:** `TestRunResponse` (`status: "queued"`)

#### `GET /api/v1/servers/{server_id}/versioning/tests/{test_id}`
Get test execution status and summary.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `TestRunResponse`

#### `GET /api/v1/servers/{server_id}/versioning/tests/{test_id}/evidence`
Retrieve structured evidence bundle (logs, mod blame diagnostics, exit codes).
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `EvidenceBundleResponse` (`test_id`, `evidence_bundle`: dict, `artifacts_purged`: bool)

#### `POST /api/v1/servers/{server_id}/versioning/tests/{test_id}/discard`
Discard an unverified or failed test run.
- **Auth:** Required (`server:test:execute`)
- **Response `200 OK`:** `TestRunResponse` (`status: "discarded"`)

### Live Refresh, Class-C Vault & Secret Vault

- `GET /api/v1/servers/{server_id}/versioning/refresh` / `POST /refresh` / `POST /rollback` / `POST /upgrade/confirm` / `POST /refresh/release-pins` (`server.{id}.versioning` / `server.{id}.edit`)
- `GET / POST / DELETE /api/v1/servers/{server_id}/versioning/class-c/snapshots` & `POST .../restore`
- `GET /api/v1/servers/{server_id}/versioning/class-c/dynamic` & `POST .../reset`
- `GET /api/v1/servers/{server_id}/versioning/secrets`, `POST /secrets/extract`, `DELETE /secrets/{key_name}`

### Isolated Branch Runtimes & Data Templates

- `GET / POST / DELETE /api/v1/servers/{server_id}/versioning/data-templates`
- `POST / PUT /api/v1/servers/{server_id}/versioning/branches/{name}/port-set/allocate` & `.../port-set`
- `GET / POST /api/v1/servers/{server_id}/versioning/branches/{name}/{runtime,run,stop,save-data-template,console,console/command}`

### GitHub Sync & Webhooks

- `GET / DELETE /api/v1/servers/{server_id}/versioning/github`, `POST /github/{deploy-key/generate,connect,credentials/rotate,fetch,push}`
- `GET /api/v1/servers/{server_id}/versioning/github/webhooks/deliveries` & `POST .../redeliver`
- `POST /api/v1/webhooks/github/{server_id}` (public HMAC-verified GitHub webhook ingress)

### Modpacks, Change Version & Loader Environment Cache

Routes defined in `backend/app/api/v1/routers/modpacks_upgrades.py` (and `settings.py` for CurseForge credentials):

- `POST /api/v1/servers/{server_id}/modpacks/{inspect,install}`
- `GET /api/v1/servers/{server_id}/upgrades`, `GET /upgrades/{upgrade_id}`, `POST /upgrades/{plan,{upgrade_id}/manual-upload,{upgrade_id}/prepare-test,{upgrade_id}/apply,{upgrade_id}/confirm,{upgrade_id}/rollback}`
- `GET / PUT /api/v1/servers/{server_id}/p55-settings`
- `GET /api/v1/lec/entries`, `POST /api/v1/lec/{prewarm,gc}`
- `GET / PUT / DELETE /api/v1/settings/integrations/curseforge`

### Simple ↔ Advanced Mode Conversion

- `POST /api/v1/servers/{server_id}/convert/to-advanced` (`server.versioning.manage`)
- `POST /api/v1/servers/{server_id}/convert/to-simple` (`server.versioning.manage`)

### Settings & Preflight

#### `GET /api/v1/servers/{server_id}/versioning/settings`
Get versioning settings for the server.
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `VersioningSettingsResponse`

#### `PUT /api/v1/servers/{server_id}/versioning/settings`
Update versioning settings for the server.
- **Auth:** Required (`server:test:configure`)
- **Body:** `UpdateVersioningSettingsRequest`
- **Response `200 OK`:** `VersioningSettingsResponse`

#### `GET /api/v1/servers/{server_id}/versioning/preflight`
Run preflight admission checks (verifies host RAM/CPU headroom, disk space, and provider capabilities).
- **Auth:** Required (`server:version:read`)
- **Response `200 OK`:** `PreflightResponse` (`reflink_supported`: bool, `available_ram_mb`: int, `available_cores`: int, `min_required_ram_mb`: int, `min_required_cores`: int, `passed`: bool, `error`: string | null)

---

## Activity

Prefix `/api/v1/servers/{server_id}/activity` (`backend/app/api/v1/routers/activity.py`).

| Method | Path | Auth | Query params | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/activity` | `server.{id}.view` | `limit` (1–200, default 50), `offset` (≥ 0, default 0), `event_type`, `from_date`, `to_date` | `200 ServerActivityLogListResponse` | Paginated server activity & audit log (`items`, `total`, `limit`, `offset`) |

---

## Operations

Prefix `/api/v1` (`backend/app/api/v1/routers/operations.py`). Tracks multi-step asynchronous operations with idempotency support (`Idempotency-Key` header).

| Method | Path | Auth | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `POST` | `/api/v1/operations` | `server:write` | `CreateOperationRequest` | — | `202 OperationDetailResponse` | Creates an operation (supports `Idempotency-Key` header) |
| `GET` | `/api/v1/operations` | `server:read` | — | `target_type`, `target_id`, `status`, `limit` (default 50) | `200 list[OperationSummaryResponse]` | Lists operations matching optional filters |
| `GET` | `/api/v1/operations/{operation_id}` | `server:read` | — | — | `200 OperationDetailResponse` | Full operation detail including step statuses |
| `POST` | `/api/v1/operations/{operation_id}/cancel` | `server:write` | — | — | `202 OperationDetailResponse` | Requests cooperative cancellation of a running/queued operation |
| `POST` | `/api/v1/operations/{operation_id}/retry` | `server:write` | — | — | `202 OperationDetailResponse` | Retries a failed operation from its retryable step |

