# REST & WebSocket API Reference

**Base URL:** `/api/v1` on the panel's origin. Use the [protected HTTPS origin](DEPLOYMENT.md#remote-panel-ingress) remotely. Base and DooD Compose do not publish the raw API.
**Content-Type:** `application/json` (responses and mutating requests, except `multipart/form-data` uploads)  
**Auth:** Browser session cookies or `Authorization: Bearer onx_…` for machine access. See [Authentication](#authentication).

> Cross-references: [Architecture](architecture/ARCHITECTURE.md), [Security](architecture/SECURITY.md), [Frontend](architecture/FRONTEND.md), [Deployment Guide](DEPLOYMENT.md)
>
> FastAPI routers and schemas own behavior. The [repository contract inventory](../contracts/README.md) checks 226 HTTP method/path pairs and one WebSocket route (227/227) against the live router and dependency shape, not authorization behavior.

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
10. [Marketplace (server-independent)](#marketplace-server-independent)
11. [Users](#users)
12. [Health](#health)
13. [Monitoring](#monitoring)
14. [Schedules](#schedules)
15. [Settings & Integrations](#settings--integrations)
16. [Software](#software)
17. [Files & Live State](#files--live-state)
18. [Setup & access mode](#setup--access-mode)
19. [Invites](#invites)
20. [Exposure & Ports](#exposure--ports)
21. [Versioning, Modpacks, Upgrades & Conversion](#versioning-modpacks-upgrades--conversion)
22. [Loader Environment Cache (LEC)](#loader-environment-cache-lec)
23. [Activity](#activity)
24. [Operations](#operations)
25. [Webhooks](#webhooks)
26. [App-level endpoints](#app-level-endpoints)
27. [WebSocket protocol](#websocket-protocol)

---

## Authentication

Browser authentication uses host-only `HttpOnly; Secure; SameSite=Lax` cookies.
`POST /api/v1/auth/login` accepts `remember_me` (default `false`). Login and refresh return nonsecret session metadata, not bearer credentials. Use the panel origin, `X-ONX-Intent: 1`, and an exact matching `Origin` for browser mutations. The cookie is session-only unless Remember Me is selected; the server enforces idle and absolute deadlines in both cases.

Machine callers use `Authorization: Bearer onx_…` API keys, scoped to the presented key and live account. Keys are shown once at creation and stored hashed; `mcs_` keys must be reissued. The RS256 browser access token lives only in its cookie and is not accepted as an API bearer token.

For a bot, open **Settings → API Keys** (on Local Panel, enable **VPS & Team Controls**). New keys from this screen include `server:read` for `GET /api/v1/servers` and `GET /api/v1/servers/{server_id}`. Check **Start**, **Stop** or **Restart** individually for `POST /api/v1/servers/{server_id}/start`, `/stop` or `/restart`. Each needs the matching `server:start`, `server:stop` or `server:restart` scope; `server:write` covers all three. Key scopes do not grant server membership. Use the panel origin, keep the key in your bot's secret store, and honor `Retry-After` on `429` (default 60 requests per minute per client IP and path).

Browser clients can list their own active sessions (`GET /api/v1/auth/sessions`), revoke one (`DELETE /api/v1/auth/sessions/{session_id}`), or revoke the others (`POST /api/v1/auth/sessions/revoke-others`). The list marks the current session explicitly. Successful bootstrap creates the Owner without signing in.

### Scope of authentication

`AuthMiddleware` enforces authentication globally across `/api/*` with the following **public** routes:

- `POST /api/v1/auth/login`
- `POST /api/v1/auth/refresh`
- `GET /api/v1/setup/status`
- `POST /api/v1/setup/bootstrap`
- `POST /api/v1/invites/verify`
- `POST /api/v1/invites/accept`
- `GET /health`
- `GET /.well-known/jwks.json`
- `POST /api/v1/users` — **public only** when initialized and in `LOCAL` access mode (`403` when uninitialized or in `GLOBAL` mode)
- `POST /api/v1/webhooks/github/{server_id}` — public endpoint verified via GitHub HMAC signature (rejects non-JSON content types with `415`)

#### Conditional visibility (not unconditionally public)

- The four API documentation endpoints and `/metrics` are unavailable on VPS, even in debug mode. The Compose frontend also blocks them.
- On Local, docs require direct loopback; metrics accept direct loopback or an authenticated Owner/admin.

#### Loopback auto-authentication (`local_zero_login`)

When no browser session or API key is presented, the `local` profile can resolve the passwordless Local Owner on a direct loopback HTTP connection. The peer and listener must be loopback, with one valid loopback `Host` on the verified listener port and no forwarding headers. Browser requests use `X-ONX-Intent: 1`; browser reads require same-origin Fetch Metadata, and mutations require exact `Origin`. An explicit host-private launcher/CLI capability can be required in Settings, without exposing it to the browser. See [Local capability operations](DEPLOYMENT.md#local-capability).

Setting a password or changing the Local authority boundary revokes affected tickets and sockets. Managed panel exposure and non-loopback binding require an Owner password.

<a id="authorization-model"></a>
### Authorization model (RBAC v2)

Canonical roles: `owner`, `admin`, `server_admin`, `viewer`. Legacy `dev` maps to `server_admin`; `member` resolves to `server_admin` if the live context shows an administrative membership or server ownership, otherwise `viewer`. Per-user `denied_permissions` constrain non-admin capabilities.

Authorization is enforced by application dependencies, middleware and handler-specific checks. The main permission dependencies are:

1. **Global permissions** (`require_permission(...)`): checks effective permissions such as `server:create`, `user:write`, or `settings:read`, with an `admin:full` bypass. Dedicated role guards apply to admin/Owner and Owner-only routes.
2. **Server-scoped RBAC** (`require_server_permission(...)` and resource-specific guards): resolves the target server, rejects conflicting IDs with `400`, and checks live roles, membership, `owner_id`, capability denials, and all-server assignment. A general read claim is not fleet-wide access.

The [contract](../contracts/permissions.yaml) uses `missing` for routes without a recognized declarative permission dependency. Authentication and in-handler account, role and scope checks still apply.

### 401 vs 403

| Status | Meaning |
|---|---|
| `401 AUTHENTICATION_ERROR` | Missing or invalid browser session or API key, or a deactivated account. |
| `403 PERMISSION_DENIED` | Caller lacks permission or self-registration is blocked. The exposure password gate instead uses `403 PASSWORD_REQUIRED_FOR_EXPOSURE`. |

---

## Status codes

| Status | Used for |
|---|---|
| `200` | Successful reads and non-creating writes |
| `201` | Resource created |
| `202` | Asynchronous operation accepted (e.g. deferred backup restore) |
| `204` | Deleted / void (no body) |
| `400` | Bad request / unmapped command error default |
| `401` | Authentication failure |
| `403` | Permission denied or policy gate |
| `404` | Resource not found |
| `409` | State conflict (e.g. `SERVER_BUSY`, `BACKUP_PINNED`, `MERGE_CONFLICT`) |
| `413` | Payload / tracked Git file too large |
| `415` | Mutating request without `Content-Type: application/json` (or `multipart/form-data` on upload routes) |
| `422` | Validation error |
| `429` | Rate limit exceeded |
| `500` | Internal / configuration error |
| `501` | Unsupported platform (`GIT_UNSUPPORTED_PLATFORM`, `CAS_UNSUPPORTED_PLATFORM`) or Prometheus unavailable |
| `502` | Upstream / health gate failure (`HEALTH_GATE_FAILED`) |
| `503` | Infrastructure / KEK / Git unavailable |
| `504` | Gateway / Git operation timeout (`GIT_TIMEOUT`) |
| `507` | Insufficient storage (`INSUFFICIENT_STORAGE`) |

---

## Error format

Application errors returned by `backend/app/api/errors.py` (`_error_response`) include both the structured contract fields and legacy compatibility fields:

```json
{
  "code": "NOT_FOUND",
  "message": "Server with id 'abc' not found",
  "details": null,
  "request_id": "req_01J...",
  "retryable": false,
  "error": "Server with id 'abc' not found",
  "error_code": "NOT_FOUND",
  "detail": "Server with id 'abc' not found",
  "timestamp": "2026-08-01T12:34:56.789012+00:00"
}
```

| Field | Type | Description |
|---|---|---|
| `code` | `string` | Machine-readable error code (`SCREAMING_SNAKE_CASE`) |
| `message` | `string` | Human-readable error message |
| `details` | `object\|null` | Optional structured context |
| `request_id` | `string` | Request correlation ID (if present) |
| `retryable` | `boolean` | `true` for `429`, `503`, `504` (unless overridden) |
| `error`, `error_code`, `detail`, `timestamp` | — | Legacy compatibility keys |

FastAPI Pydantic request-validation failures return `422` with `{"detail": [...]}`.

### Error codes → HTTP status mapping

`_ERROR_STATUS_MAP` in `backend/app/api/errors.py` maps ~80 domain error codes (unmapped codes default to `400`):

| HTTP | Representative `code` values |
|---|---|
| `401` | `AUTHENTICATION_ERROR` |
| `403` | `PERMISSION_DENIED`, `PASSWORD_REQUIRED_FOR_EXPOSURE` |
| `404` | `NOT_FOUND`, `SERVER_NOT_RUNNING`, `OPERATION_NOT_FOUND` |
| `409` | `CONFLICT`, `SERVER_BUSY`, `BACKUP_PINNED`, `PORT_OCCUPIED`, `MERGE_CONFLICT`, `DIRTY_WORKTREE`, `BRANCH_RUNTIME_ACTIVE`, `UPGRADE_BLOCKED`, `CURSEFORGE_API_KEY_MISSING`, `MANUAL_DOWNLOAD_REQUIRED`, `LEC_MISSING`, `OPERATION_CONCURRENCY_CONFLICT` |
| `413` | `GIT_TRACKED_FILE_TOO_LARGE` |
| `422` | `VALIDATION_ERROR`, `INVALID_PLUGIN_JAR`, `INVALID_SERVER_STATE`, `MODPACK_FORMAT_INVALID`, `NO_COMPATIBLE_VERSION`, `CLIENT_ONLY_MOD`, `HOSTILE_EXECUTABLE_REJECTED`, `UNTRUSTED_DOWNLOAD_HOST` |
| `429` | `RATE_LIMIT_EXCEEDED` |
| `500` | `INTERNAL_ERROR`, `UNEXPECTED_ERROR`, `HANDLER_NOT_FOUND`, `GIT_CONFIGURATION_ERROR`, `FILESYSTEM_CLEANUP_FAILED`, `GUARD_CONFIGURATION_ERROR` |
| `501` | `GIT_UNSUPPORTED_PLATFORM`, `CAS_UNSUPPORTED_PLATFORM` |
| `502` | `HEALTH_GATE_FAILED` |
| `503` | `INFRASTRUCTURE_ERROR`, `GIT_UNAVAILABLE`, `MASTER_KEK_MISSING`, `MASTER_KEK_INVALID`, `SECURITY_PERMISSION_ERROR` |
| `504` | `GIT_TIMEOUT` |
| `507` | `INSUFFICIENT_STORAGE` |
| `400` | Any unmapped command error code |

---

## Rate limiting

`RateLimitMiddleware` defaults to **60 requests per 60 seconds** keyed by `f"{client_ip}:{path}"`. The limit is dynamically read from `get_live_settings().rate_limit_per_minute` on each request and hot-reloaded via `update_max_requests`. Exceeding the limit returns `429` with a `Retry-After` header; no `X-RateLimit-*` headers are emitted.

WebSocket message rate limiting is separate (see [WebSocket protocol](#websocket-protocol)).

---

## Conventions

- **Response shape:** Most endpoints return a raw object, array, or dict. Paginated catalog/feed endpoints (Marketplace search/versions, Plugins marketplace search/versions, Activity) return paginated envelopes (`{items, total/total_hits, offset, limit}`).
- **Resource IDs:** Server-generated UUID-style strings referenced via path parameters.
- **Timestamps:** UTC ISO-8601.
- **Mutating commands:** Return command handler result dicts via `check_command_result()` (typically `{"success": true, ...}`).

---

## Auth endpoints

Prefix `/api/v1/auth`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/auth/login` | Same-origin intent | `LoginRequest` | `200 LoginResponse` | Sets session cookies and returns metadata |
| `POST` | `/api/v1/auth/refresh` | Refresh cookie and same-origin intent | — | `200 RefreshResponse` | Rotates cookies without extending idle time |
| `POST` | `/api/v1/auth/logout` | Same-origin intent | — | `200 LogoutResponse` | Revokes the affected browser session and clears cookies |
| `GET` | `/api/v1/auth/me` | Authenticated | — | `200 dict` | Current user info |
| `GET` | `/api/v1/auth/api-keys` | Authenticated | — | `200 list[ApiKeyResponse]` | Active keys for current user (`key` is `null`) |
| `POST` | `/api/v1/auth/api-keys` | `user:write` | `ApiKeyCreateRequest` | `201 ApiKeyResponse` | **Plaintext `key` returned only here** |
| `DELETE` | `/api/v1/auth/api-keys/{api_key_id}` | `user:write` | — | `204` | Revokes an API key |
| `GET` | `/api/v1/auth/sessions` | Browser session | — | `200 list[SessionItemResponse]` | Lists own sessions |
| `DELETE` | `/api/v1/auth/sessions/{session_id}` | Browser session and same-origin intent | — | `204` | Revokes one own session |
| `POST` | `/api/v1/auth/sessions/revoke-others` | Browser session and same-origin intent | — | `200 RevokeOtherSessionsResponse` | Revokes other own sessions |

### Request / response schemas

`LoginRequest`: `username` or `email` (identifier aliases), and `password` (min 1 char). A nonempty `username` takes precedence; the selected value is trimmed and looked up by username first, then by email if no username matches. The UI sends `username` even when the Username field contains an email address.

`LoginResponse` and `RefreshResponse` contain `authenticated`, `session_id`, `remember_me`, `expires_in`, `idle_expires_at`, and `absolute_expires_at`; login also returns user identity. Neither response returns credentials. Logout returns `authenticated: false` and `logged_out: true`.

`ApiKeyCreateRequest`: `name` (required, min 1), `permissions` (list of strings, default `[]`).

`ApiKeyResponse`: `api_key_id`, `name`, `prefix` (`"onx_..."`), `key` (`null` except on creation), `permissions`, `expires_at`, `is_revoked`, `created_at`.

---

## Servers

Prefix `/api/v1/servers`.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/available-port` | `server:create` | — | — | `200 dict` | Returns `{"port": <int>}` — first free port ≥ 25565 |
| `GET` | `/api/v1/servers` | Authenticated; server visibility filter | — | `status`, `group_id`, `name_search`, `minecraft_version` | `200 list[ServerResponse]` | Returns only accessible servers |
| `POST` | `/api/v1/servers` | `server:create` | `ServerCreateRequest` | — | `201 dict` | Creates a server; creator becomes `owner_id` |
| `POST` | `/api/v1/servers/scan` | `server:write` | `ScanDirectoryRequest` | — | `200 ScanResult` | Scans an uploaded staging directory by `import_id` |
| `POST` | `/api/v1/servers/import` | `server:write` | `ImportServerRequest` | — | `201 dict` | Finalizes server import from staging directory |
| `POST` | `/api/v1/servers/import/upload` | `server:write` | `multipart/form-data` (`file`: `.zip`) | — | `200 ScanResult` | Uploads `.zip`, extracts to staging, and scans |
| `GET` | `/api/v1/servers/{server_id}` | `server.{id}.view` | — | `branch` (optional) | `200 ServerDetailResponse` | Full server detail (branch-aware in Advanced Mode) |
| `PATCH` | `/api/v1/servers/{server_id}` | `server.{id}.settings` | `ServerUpdateRequest` | `branch` (optional) | `200 dict` | Update properties/memory/CPU/mode settings (edits branch worktree when `branch` is set) |
| `DELETE` | `/api/v1/servers/{server_id}/settings/pending` | `server.{id}.settings` | — | — | `200 dict` | Discards pending settings changes queued for restart |
| `DELETE` | `/api/v1/servers/{server_id}` | `server:delete` | — | — | `204` | Delete server |
| `POST` | `/api/v1/servers/{server_id}/start` | `server.{id}.power` | — | — | `200 dict` | Start server |
| `POST` | `/api/v1/servers/{server_id}/stop` | `server.{id}.power` | `ServerActionRequest` | — | `200 dict` | Stop server; body `reason` (default `""`) |
| `GET` | `/api/v1/servers/{server_id}/isolation` | `admin:full` | — | — | `200 dict` | Owner/admin only. Check the last successful isolation against current runtime and route state. |
| `POST` | `/api/v1/servers/{server_id}/isolation` | `admin:full` | — | — | `200 dict` | Owner/admin only. Force stop this server and its branch runtimes, disable managed routes, and audit the outcome. Unconfirmed isolation returns 409. Manual forwarding remains configured; review before starting and re-enabling exposure. |
| `POST` | `/api/v1/servers/{server_id}/restart` | `server.{id}.power` | — | — | `200 dict` | Restart server |
| `POST` | `/api/v1/servers/{server_id}/retry-provisioning` | `server.{id}.settings` | — | — | `200 dict` | Retry failed server provisioning |
| `GET` | `/api/v1/servers/{server_id}/console` | `server.{id}.console.view` | — | `tail` (default `100`, 1–10000), `since_start` (bool, default `false`), `branch` (optional) | `200 ConsoleResponse` | Recent console lines |
| `GET` | `/api/v1/servers/{server_id}/crash-reports` | `server.{id}.files.logs` | — | `limit` (default `5`, 1–50) | `200 list[CrashReportSummaryResponse]` | Parsed crash reports with blamed mod and stack snippet |
| `POST` | `/api/v1/servers/{server_id}/command` | `server.{id}.console` | `CommandRequest` | `branch` (optional) | `200 dict` | Sends console command (`404 SERVER_NOT_RUNNING` if stopped) |
| `GET` | `/api/v1/servers/{server_id}/runtime` | `server.{id}.view` | — | `branch` (optional) | `200 RuntimeDiagnosticsResponse` | Live runtime diagnostics (isolated to the selected branch when `branch` is set) |
| `GET` | `/api/v1/servers/runtime/ownership` | Admin/Owner with `server:read` | — | — | `200 RuntimeOwnershipResponse` | Observational host-wide orphan/conflict snapshot, including legacy `orphan_tmux` evidence |
| `POST` | `/api/v1/servers/runtime/ownership/claim` | `server:write` | — | `server_id` (query) | `200 ClaimLocalhostResponse` | Claim localhost ownership for a server |
| `GET` | `/api/v1/servers/{server_id}/runtime/validate` | `server.{id}.view` | — | — | `200 ValidationChainResponse` | Runs ownership validation chain |
| `POST` | `/api/v1/servers/reconcile` | `server:write` | `ReconcileRequest` (optional) | — | `200 dict` | Runtime reconciliation + orphan cleanup (`scope` defaults `project_owned`) |
| `POST` | `/api/v1/servers/refresh` | `server:write` | — | `dry_run` (bool, default `false`) | `200 ReconciliationResultResponse` | Filesystem reconciliation (DB ↔ disk) |

Owner-only `GET /api/v1/runtime/drain` previews main runtime targets; `POST /api/v1/runtime/drain` executes the confirmation and returns per-server results. Admin/Owner `GET /api/v1/update` reports native update status; `POST /api/v1/update/preview` authorizes a tag and bundle SHA-256. Apply and rollback use the host CLI.

### Request schemas

`ServerCreateRequest` (`backend/app/api/v1/schemas/server.py`):

| Field | Type | Default | Constraints |
|---|---|---|---|
| `name` | string | — | required, 1–128 chars |
| `server_type` | string | `"vanilla"` | `vanilla`, `paper`, `purpur`, `spigot`, `fabric`, `forge`, `neoforge`, `quilt` |
| `minecraft_version` | string | `"1.20.4"` | regex `^\d+\.\d+(\.\d+)?$` |
| `mode` | string | `"simple"` | `"simple"` or `"advanced"`; Forge and NeoForge require `"simple"` |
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

Forge creation supports Minecraft 1.17.1–1.20.1. Modpack installation requires a POSIX backend. See the [Software Matrix](architecture/ARCHITECTURE.md#software-support) for supported loaders and workflows.

`ServerUpdateRequest`: `name` (string|null), `properties` (dict, default `{}`), `min_memory_mb` (int|null), `max_memory_mb` (int|null), `cpu_cores` (int|null), `cpu_affinity` (string|null), `java_args` (list[string]|null), `startup_timeout_seconds` (int|null, 30–1800).

`ServerActionRequest`: `reason` (string, default `""`).

`CommandRequest`: `command` (string, required, min 1).

`ReconcileRequest`: `scope` (string, default `"project_owned"`, one of `project_owned` | `system_wide`).

`ScanDirectoryRequest`: `import_id` (string, required, 16 hex chars).

`ImportServerRequest`: `import_id` (string, required), `name` (string, required), `server_type` (default `"vanilla"`), `minecraft_version` (default `"latest"`), plus optional overrides matching `ServerCreateRequest`.

### Response schemas

`ServerResponse` includes: `server_id`, `name`, `server_type`, `minecraft_version`, `mode` (`"simple"` | `"advanced"`), `status`, `group_id`, `port`, `motd`, `max_players`, `gamemode`, `difficulty`, `created_at`, `updated_at`, `provisioning_error`, `provisioning_retryable`, `startup_timeout_seconds`.

`ServerDetailResponse` = `ServerResponse` + `min_memory_mb`, `max_memory_mb`, `java_args`, `cpu_cores`, `cpu_affinity`, `raw_properties`, `spawn_protection`, `pvp`, `enable_command_block`, `online_mode`, `whitelist`, `view_distance`, `simulation_distance`, and nullable deployment fields (`provider`, `deployment_host`, `deployment_port`, `deployment_pid`, `location_type`, `location_uri`, `root_path`, `working_directory`, `startup_jar`, `startup_command`, `primary_world`).

`RuntimeDiagnosticsResponse` includes `server_id`, `server_name`, `status`, `alive`, `pid`, `provider`, `uptime_seconds`, `heartbeat_age_seconds`, `startup_duration_seconds`, `restart_count`, `failure_code`, `failure_reason`, `last_logs`, `last_exception`, `last_verification_timestamp`, `supervised`, `runtime_handle`, `provider_status`, `last_crash_time`, `port`, `port_owner`, `tmux_session` (legacy), `jvm_command`, `owner_conflicts`, `validation_chain`.

`RuntimeOwnershipResponse`: `timestamp`, `active_servers`, `orphan_tmux` (legacy), `orphan_processes`, `stale_db_records`, `conflicts`, `localhost_owner`, `total_orphans`.

---

## Backups

Prefix `/api/v1/backups`. Encryption is configured via `ONX_BACKUP_ENCRYPTION_KEY_PATH` (not per-request fields). Deleting a pinned backup returns `409 BACKUP_PINNED`.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/backups` | Authenticated; `backups.view` scope | — | `server_id` (optional) | `200 list[BackupResponse]` | Filters by accessible servers; `403` for an explicitly requested unauthorized server |
| `POST` | `/api/v1/backups` | `server.{id}.backups` | `CreateBackupRequest` | — | `201 dict` | Starts a backup job |
| `GET` | `/api/v1/backups/{backup_id}` | `backup:read` | — | — | `200 BackupResponse` | |
| `DELETE` | `/api/v1/backups/{backup_id}` | `backup:delete` | — | — | `204` | Rejects pinned backups with `409 BACKUP_PINNED` |
| `POST` | `/api/v1/backups/{backup_id}/restore` | `backup:restore` | — | — | `200 dict` | Restore from backup (`202` when deferred) |
| `POST` | `/api/v1/backups/{backup_id}/verify` | `backup:read` | — | — | `200 VerifyBackupResponse` | Integrity/checksum/artifact verification |

### Schemas

`CreateBackupRequest`:
- `server_id` (string, required)
- `backup_type` (`full` | `worlds` | `world` | `nether` | `end` | `plugins` | `config`, default `"full"`)
- `tier` (`tier_1` | `tier_2`, default `"tier_1"`)
- `archive_format` (`tar.zst` | `tar.gz`, default `"tar.zst"`)
- `include_cas_jars` (bool, optional)

`BackupResponse`: `backup_id`, `server_id`, `server_name`, `server_deleted`, `backup_type`, `tier`, `pinned`, `origin` (`user` | `system`), `can_unpin`, `status`, `size_bytes`, `checksum`, `error_message`, `created_at`, `completed_at`.

`VerifyBackupResponse`: `backup_id`, `valid` (bool), `checksum_valid` (bool), `size_valid` (bool), `artifact_present` (bool), `artifact_matches` (bool), `artifact_error` (string|null).

---

## Plugins

Prefix `/api/v1/servers/{server_id}/plugins`.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/plugins` | `server.{id}.plugins.view` | — | `branch` (Advanced, default `main`) | `200 list[PluginResponse]` | Simple reconciles disk inventory; Advanced reads the selected branch |
| `POST` | `/api/v1/servers/{server_id}/plugins/reconcile` | `server.{id}.plugins` | — | — | `200 dict` | Explicit Simple Mode rescan; rejected in Advanced Mode |
| `GET` | `/api/v1/servers/{server_id}/plugins/marketplace/search` | `server.{id}.plugins` | — | `query`, `limit`, `offset`, `project_type`, `loader`, `game_version`, `category`, `server_side`, `sort`, `compatible_only`, `branch` | `200 PluginSearchResultsResponse` | Paginated Modrinth search. Set `server_side` to `required` or `optional` to filter by server environment. |
| `GET` | `/api/v1/servers/{server_id}/plugins/marketplace/projects/{project_id}/versions` | `server.{id}.plugins` | — | `limit`, `offset` | `200 PluginVersionsResponse` | Versions + best-version selection (`selected`, `notice`, `notice_kind`) |
| `POST` | `/api/v1/servers/{server_id}/plugins/marketplace/install` | `server.{id}.plugins` | `InstallModrinthPluginRequest` | — | `201 InstallModrinthPluginResponse` | Downloads `.jar` (SHA-1/SHA-512 verified) |
| `GET` | `/api/v1/servers/{server_id}/plugins/{plugin_id}` | `server.{id}.plugins.view` | — | — | `200 PluginResponse` | Single plugin detail |
| `DELETE` | `/api/v1/servers/{server_id}/plugins/{plugin_id}` | `server.{id}.plugins` | — | — | `204` | Marks `pending_deletion`; removed on next start/restart |
| `POST` | `/api/v1/servers/{server_id}/plugins/{plugin_id}/enable` | `server.{id}.plugins` | — | — | `200 dict` | Enable plugin |
| `POST` | `/api/v1/servers/{server_id}/plugins/{plugin_id}/disable` | `server.{id}.plugins` | — | — | `200 dict` | Disable plugin |
| `POST` | `/api/v1/servers/{server_id}/plugins/upload` | `server.{id}.plugins` | `multipart/form-data` (`file`) | — | `201 dict` | Upload local `.jar` into server addon directory |
| `POST` | `/api/v1/servers/{server_id}/plugins/toggle` | `server.{id}.plugins` | `ToggleModStateRequest` | — | `200 dict` | Toggle plugin/mod enabled status |

### Schemas

`ToggleModStateRequest`: `mod_id` (string|null), `plugin_id` (string|null), `enabled` (bool).

`InstallModrinthPluginRequest`: `server_id`, `project_id` (required), `version_id` (optional), `minecraft_version` (optional).

`InstallModrinthPluginResponse`: `plugin_id`, `version`, `filename`, `source`, `notice`, `notice_kind`.

`PluginResponse`: `plugin_id`, `server_id`, `name`, `version`, `description`, `author`, `status`, `source`, `filename`, `dependencies`, `installed_at`, `updated_at`.

---

## Marketplace (server-independent)

Prefix `/api/v1/marketplace`. Global catalog routes with no `server_id` context.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/marketplace/search` | Contract: `plugin:manage`; runtime: `plugin:manage`, `admin:full`, or `server_admin` with server access and no `plugins` denial | — | `query`, `limit`, `offset`, `project_type`, `loader`, `game_version`, `category`, `server_side`, `sort` | `200 PluginSearchResultsResponse` | Paginated Modrinth search `{items, total_hits, offset, limit}`. Use `project_type=modpack` for server-installable packs. Set `server_side` to `required` or `optional` to filter by server environment. |
| `GET` | `/api/v1/marketplace/projects/{project_id}` | Contract: `plugin:manage`; runtime: same guard as search | — | — | `200 PluginProjectResponse` | Full project detail (`description`, `body`, `game_versions`, `loaders`, nullable URLs) |
| `GET` | `/api/v1/marketplace/projects/{project_id}/versions` | Contract: `plugin:manage`; runtime: same guard as search | — | `limit` (default 20, max 50), `offset` (default 0) | `200 PluginVersionsResponse` | All versions (`selected` is always `null`; `total` = full count) |

---

## Users

Prefix `/api/v1/users`.

- While **uninitialized**, `POST /api/v1/users` returns `403`.
- In **`GLOBAL`** access mode, `POST /api/v1/users` returns `403` (registration must use `POST /api/v1/invites/accept`).
- In **`LOCAL`** access mode on an initialized instance, `POST /api/v1/users` allows public self-registration with the default `viewer` role.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/users` | `user:read` | — | `200 list[UserResponse]` | List users |
| `POST` | `/api/v1/users` | Public* | `CreateUserRequest` | `201 UserResponse` | Public only when initialized in `LOCAL` mode |
| `POST` | `/api/v1/users/manage` | `user:write` (admin/owner) | `AdminCreateUserRequest` | `201 UserResponse` | Admin/Owner user creation with roles, server scope, and `denied_permissions` |
| `GET` | `/api/v1/users/{user_id}` | Self or admin/Owner | — | `200 UserResponse` | `403` for an unauthorized caller; `404` if not found |
| `PATCH` | `/api/v1/users/{user_id}` | `user:write` | `UpdateUserRequest` | `200 UserResponse` | Update email, display name, or active status |
| `PUT` | `/api/v1/users/{user_id}/access` | `user:write` (admin/owner) | `UpdateUserAccessRequest` | `200 UserResponse` | Update role, `server_ids`, `all_servers_access`, `denied_permissions`, `is_active` |
| `DELETE` | `/api/v1/users/{user_id}` | `user:delete` | — | `204` | Delete user |

### Schemas

`CreateUserRequest`: `email` (validated), `password` (min 8 chars), `display_name` (1–128 chars).

`AdminCreateUserRequest`: `username`, `email` (string|null), `password` (min 8 chars), `display_name` (string|null, max 128), `role` (default `"viewer"`), `server_ids` (list[str]), `all_servers_access` (bool, default `false`), `denied_permissions` (list[str]), `is_active` (bool, default `true`).

`UpdateUserRequest`: `email` (string|null), `display_name` (string|null), `is_active` (bool|null).

`UpdateUserAccessRequest`: `role` (str), `server_ids` (list[str]), `all_servers_access` (bool, default `false`), `denied_permissions` (list[str]), `is_active` (bool|null).

`UserResponse`: `user_id`, `username`, `email`, `display_name`, `is_active`, `roles`, `global_role`, `permissions`, `denied_permissions`, `all_servers_access`, `assigned_server_ids`, `server_memberships`, `owned_server_ids`, `created_at`, `last_login_at`.

---

## Health

Prefix `/api/v1/health`.

| Method | Path | Auth / Contract | Query params | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/health/status/{server_id}` | `server.{id}.view` | — | `200 HealthStatusResponse` | `status` is `"unknown"` when no record exists |
| `POST` | `/api/v1/health/evaluate/{server_id}` | `server.{id}.view` | — | `200 dict` | Triggers health evaluation |
| `GET` | `/api/v1/health/timeline/{server_id}` | `server.{id}.view` | `limit` (default `100`, 1–10000) | `200 HealthTimelineResponse` | State-change history |
| `GET` | `/api/v1/health/dashboard` | Authenticated; server visibility filter | — | `200 HealthDashboardResponse` | Counts and summaries reflect accessible servers |

### Schemas

`HealthStatusResponse`: `server_id`, `status` (`healthy` | `warning` | `critical` | `broken` | `unknown` | `pending`), `previous_status`, `contributing_factors`, `trend`, `confidence`, `last_updated`.

`HealthTimelineResponse`: `{"entries": [{"server_id", "previous_status", "new_status", "contributing_factors", "timestamp"}]}`.

`HealthDashboardResponse`: `total_servers`, `healthy`, `warning`, `critical`, `broken`, `unknown`, `pending`, `servers`.

---

## Monitoring

Prefix `/api/v1/monitoring`.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/monitoring/metrics` | `server.{id}.view` | — | `server_id` (required), `branch` (optional), `limit` (default `100`, 1–10000) | `200 list[dict]` | `tps`, `players`, `ram_used_mb`, `cpu_percent`, `timestamp` |
| `GET` | `/api/v1/monitoring/host-resources` | Owner/admin/server_admin | — | — | `200 dict` | Observational host CPU/RAM budget and per-server allocation; viewers get `403` |
| `POST` | `/api/v1/monitoring/alerts/{server_id}` | `server.{id}.settings` | `CreateAlertRuleRequest` | — | `201 dict` | Create alert rule |
| `GET` | `/api/v1/monitoring/alerts` | Authenticated; server `view` scope | — | `server_id` (optional) | `200 list[dict]` | Returns rules for accessible servers |
| `DELETE` | `/api/v1/monitoring/alerts/{alert_rule_id}` | `settings:write` (contract) | — | — | `204` | Admin/Owner or `settings` access on the rule's server |

`CreateAlertRuleRequest`: `metric_name` (string, required), `condition` (default `"gt"`), `threshold` (float, required), `severity` (default `"warning"`), `cooldown_minutes` (int, default `15`, ≥ 1).

---

## Schedules

Prefix `/api/v1/schedules`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/schedules` | Contract: `settings:read` (marked `missing`); runtime: authenticated, with server `backups.view` filtering | `server_id` query (optional) | `200 list[dict]` | Global jobs are admin/Owner only; explicitly requesting an unauthorized server returns `403` |
| `POST` | `/api/v1/schedules` | Contract: `settings:write`; runtime: admin/Owner or `backups` on the server identified by `params.server_id` | `CreateScheduleRequest` | `201 dict` | Non-admin/Owner callers can create only server backup schedules |
| `DELETE` | `/api/v1/schedules/{schedule_id}` | Contract: `settings:write`; runtime: admin/Owner or `backups` on the job's server | — | `204` | Global jobs are admin/Owner only |

`CreateScheduleRequest`: `name` (string|null), `cron_expression` (default `"0 0 * * *"`), `task_name` (default `"run_backup_task"`; `"backup"` is an alias), `params` (dict, default `{}`), `enabled` (bool, default `true`).

---

## Settings & Integrations

Prefix `/api/v1/settings`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/settings` | `settings:read` | — | `200 dict` | Live settings + `requires_restart` list |
| `PATCH` | `/api/v1/settings` | `settings:write` | `dict` | `200 dict` | Persists to `config/settings.yaml` and hot-reloads live settings |
| `GET` | `/api/v1/settings/integrations/curseforge` | `settings:read` | — | `200 dict` | CurseForge integration configuration status |
| `PUT` | `/api/v1/settings/integrations/curseforge` | `settings:write` | `dict` | `200 dict` | Configure CurseForge API key |
| `DELETE` | `/api/v1/settings/integrations/curseforge` | `settings:write` | — | `204` | Remove stored CurseForge API key |

---

## Software

Prefix `/api/v1/software`.

See the [software support matrix](architecture/ARCHITECTURE.md#software-support).

| Method | Path | Auth / Contract | Response | Notes |
|---|---|---|---|---|
| `GET` | `/api/v1/software` | Authenticated | `200 list[dict]` | Supported software types (`type`, `name`, `description`, `url`, `supports_versions`) |
| `GET` | `/api/v1/software/{software_type}/versions` | Authenticated | `200 list[string]` | Available versions; `404` for unknown `software_type` |

---

## Files & Live State

Prefix `/api/v1/servers/{server_id}/files`. Sensitive files (`.env`, `.env.*`) and protected metadata directories (`.git`, `.onx`, `.onx-manager`) are rejected with `403`. Reads and downloads of `server.properties` automatically redact `rcon.password`, and writes preserve the stored password when the redacted placeholder is sent back.

| Method | Path | Auth / Contract | Request body | Query params | Response | Notes |
|---|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/files` | `server.{id}.files.read` | — | `path` (default `""`), `branch` (optional), `scope` (optional: `logs`) | `200 list[FileEntryResponse]` | List directory entries |
| `GET` | `/api/v1/servers/{server_id}/files/content` | `server.{id}.files.read` | — | `path` (required), `branch` (optional), `scope` (optional: `logs`) | `200 FileContentResponse` | Read text file (`rcon.password` redacted in `server.properties`) |
| `PUT` | `/api/v1/servers/{server_id}/files/content` | `server.{id}.files` | `WriteFileContentRequest` | `path` (required), `branch` (optional) | `200 FileContentResponse` | Atomic write text file (writes branch worktree on non-main branches) |
| `DELETE` | `/api/v1/servers/{server_id}/files` | `server.{id}.files` | — | `path` (required), `branch` (optional) | `204` | Delete file or directory (cannot delete server root) |
| `POST` | `/api/v1/servers/{server_id}/files/upload` | `server.{id}.files` | `multipart/form-data` (`file`) | `path` (default `""`), `branch` (optional) | `201 FileEntryResponse` | Upload file |
| `GET` | `/api/v1/servers/{server_id}/files/download` | `server.{id}.files.read` | — | `path` (required), `branch` (optional), `scope` (optional: `logs`) | `200 FileResponse` | Download file (`rcon.password` redacted in `server.properties`) |
| `POST` | `/api/v1/servers/{server_id}/files/mkdir` | `server.{id}.files` | — | `path` (required), `branch` (optional) | `201 FileEntryResponse` | Create directory |
| `POST` | `/api/v1/servers/{server_id}/files/resolve-addon-config` | `server.{id}.files.read` | `ResolveAddonConfigRequest` | — | `200 ResolveAddonConfigResponse` | Resolve a plugin/mod config directory or file; on a writable branch, imports missing generated Class-B files from the live root |
| `GET` | `/api/v1/servers/{server_id}/files/live-state` | `server.{id}.files.read` | — | `path` (optional) | `200 list[FileEntryResponse]` | List live-state directory entries |
| `GET` | `/api/v1/servers/{server_id}/files/live-state/content` | `server.{id}.files.read` | — | `path` (required) | `200 FileContentResponse` | Read live-state file content |
| `PUT` | `/api/v1/servers/{server_id}/files/live-state/content` | `server.{id}.files` | `WriteFileContentRequest` | `path` (required) | `200 FileContentResponse` | Write live-state file content |

### Schemas

`FileEntryResponse`: `{"name": "server.properties", "path": "server.properties", "is_dir": false, "size": 1024}`.

`FileContentResponse`: `{"path": "server.properties", "content": "...", "is_binary": false}`.

`WriteFileContentRequest`: `content` (string, required).

---

## Setup & access mode

Prefix `/api/v1/setup`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/setup/status` | Public | — | `200 SystemStatusResponse` | Initialization state, `access_mode`, `deployment_profile`, `password_configured`, `auth_mode`, `bootstrap_token_required` |
| `PUT` | `/api/v1/setup/local-capability` | Local Owner with verified capability | `LocalCapabilityPolicy` | `200 LocalCapabilityPolicy` | Update the local capability policy from a verified launcher or CLI |
| `POST` | `/api/v1/setup/bootstrap` | Public | `BootstrapRequest` | `201 BootstrapResponse` | Single-use Owner creation; no session issued; continue to Login |
| `POST` | `/api/v1/setup/credentials` | `owner` | `ConfigureCredentialsRequest` | `200 BootstrapResponse` | Sets credentials, revokes Local authority, and requires explicit login |
| `PUT` | `/api/v1/setup/access-mode` | `owner` | `AccessModeRequest` | `200 SystemStatusResponse` | Flips `LOCAL` ↔ `GLOBAL`; `400` if uninitialized |

### Registration behavior by access mode

| Access mode | `POST /api/v1/users` self-registration | Invitations |
|---|---|---|
| `LOCAL` | Public after initialization — new users get `viewer` | Optional |
| `GLOBAL` | `403` — use the invite flow | Required |

See the [access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix). `GLOBAL` is an access mode, not the `global:*` permission.

### Schemas

`BootstrapRequest`: `username` or `email` (at least one), `password` (min 8 chars), optional `display_name`, optional `access_mode` (`"LOCAL"` or `"GLOBAL"`, defaults by profile/bind), `bootstrap_token` (required when `bootstrap_token_required` is `true`).

`ConfigureCredentialsRequest`: `username` (1–128 chars), `password` (min 8 chars), optional `display_name`, optional `email`.

`SystemStatusResponse`: `initialized`, `access_mode`, `user_count`, `version`, `advanced_mode_enabled`, `deployment_profile`, `password_configured`, `auth_mode`, `bootstrap_token_required`.

---

## Invites

Prefix `/api/v1/invites`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/invites` | `user:write` | `CreateInviteRequest` | `201 CreateInviteResponse` | Issue invitation (global role and/or server memberships) |
| `GET` | `/api/v1/invites` | `user:write` | — | `200 list[...]` | List invitations (token hash never returned) |
| `DELETE` | `/api/v1/invites/{invite_id}` | `user:write` | — | `204` | Revoke invitation (`status → REVOKED`) |
| `POST` | `/api/v1/invites/verify` | Public | `VerifyInviteRequest` | `200 VerifyInviteResponse` | Check token validity (`{valid, email, expires_at}`) |
| `POST` | `/api/v1/invites/accept` | Public | `AcceptInviteRequest` | `201 AcceptInviteResponse` | Redeem token and create account |

### Schemas

`CreateInviteRequest` (`invites.py`): `email` (optional), `role` (optional), `global_role` (optional, default `None` — effective fallback `viewer`), `server_id` (optional), `server_ids` (list[str], optional), `server_role` (optional), `all_servers_access` (bool, default `false`), `denied_permissions` (list[str], optional), `max_uses` (int, default `1`), `expires_in_hours` (int, default `48`).

`VerifyInviteRequest`: `token` (string, required).

`AcceptInviteRequest`: `token`, `email`, `password`, `display_name`.

---

## Exposure & Ports

Defined in `backend/app/api/v1/routers/exposure.py`.

### Agent & Panel Exposure

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/exposure/agent` | `exposure.credentials.manage` | — | `200 dict` | Host status; `claim_code` and `claim_url` are available only during an active claim. |
| `POST` | `/api/v1/exposure/agent/claim` | `owner` | — | `201 dict` | Use `?restart=true` to replace an active claim. If cleanup fails, retry or remove tunnels manually. `?force=true` skips cleanup and may leave public tunnels on the account. |
| `POST` | `/api/v1/exposure/agent/reset` | `owner` | — | `200 dict` | Reset Playit.gg agent state |
| `POST` | `/api/v1/exposure/agent/restart` | `exposure.credentials.manage` | — | `200 dict` | Restart Playit.gg host agent without resetting credentials or tunnels |
| `POST` | `/api/v1/exposure/agent/reconcile` | `exposure.credentials.manage` | — | `200 dict` | Reconcile agent runtime |
| `POST` | `/api/v1/exposure/stop-all` | `owner` | — | `200 dict` | Stop all active exposure tunnels |
| `POST` | `/api/v1/exposure/credentials/remove` | `owner` | — | `200 dict` | Remove stored exposure credentials |
| `GET` | `/api/v1/exposure/panel` | `owner` | — | `200 dict` | Get panel exposure settings |
| `PUT` | `/api/v1/exposure/panel` | `owner` | `dict` | `200 dict` | Update panel exposure settings |

### Server Exposure & Companion Ports

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/exposure` | `server.{id}.exposure.view` | — | `200 dict` | Optional `branch` selects the runtime. `probe=true` tests the Java TCP endpoint, not companion UDP services. |
| `PUT` | `/api/v1/servers/{server_id}/exposure` | `server.{id}.exposure` | `dict` | `200 dict` | Replace server exposure config |
| `PATCH` | `/api/v1/servers/{server_id}/exposure` | `server.{id}.exposure` | `dict` | `200 dict` | Update server exposure config |
| `DELETE` | `/api/v1/servers/{server_id}/exposure` | `server.{id}.exposure` | — | `204` | Disable/delete server exposure |
| `GET` | `/api/v1/servers/{server_id}/exposure/targets` | `server.{id}.exposure.view` | — | `200 list[dict]` | List exposure targets |
| `POST` | `/api/v1/servers/{server_id}/exposure/targets` | `server.{id}.exposure` | `dict` | `201 dict` | Create exposure target |
| `PUT` | `/api/v1/servers/{server_id}/exposure/targets/{target_id}` | `server.{id}.exposure` | `dict` | `200 dict` | Update exposure target |
| `GET` | `/api/v1/servers/{server_id}/ports` | `server.{id}.exposure.view` | — | `200 list[dict]` | List registered companion ports |
| `POST` | `/api/v1/servers/{server_id}/ports` | `server.{id}.exposure` | `dict` | `201 dict` | Register companion port |
| `DELETE` | `/api/v1/servers/{server_id}/ports/{port_id}` | `server.{id}.exposure` | — | `204` | Remove companion port |

---

## Versioning, Modpacks, Upgrades & Conversion

### Branches & Protection

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/branches` | `server:version:read` | — | `200 list[dict]` | List Git branches |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches` | `server:version:commit` | `dict` | `201 dict` | Create branch |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/branches/{name}` | `server:version:commit` | — | `204` | Delete branch |
| `GET` | `/api/v1/servers/{server_id}/versioning/branches/{name}/history` | `server:version:read` | — | `200 list[dict]` | Branch commit history |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/archive` | `server:version:commit` | — | `200 dict` | Archive branch |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/destroy` | `server:version:commit` | — | `200 dict` | Destroy branch worktree/runtime |
| `GET` | `/api/v1/servers/{server_id}/versioning/branches/{name}/protection` | `server:version:read` | — | `200 dict` | Get branch protection rules |
| `PUT` | `/api/v1/servers/{server_id}/versioning/branches/{name}/protection` | `server:version:branch:protect` | `dict` | `200 dict` | Set branch protection rules |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/branches/{name}/protection` | `server:version:branch:protect` | — | `204` | Remove branch protection rules |

### Branch Runtime, Console, Ports & Data Templates

Use `GET /api/v1/monitoring/metrics?server_id=<id>&branch=<name>` for branch samples. The collector keeps at most 120 samples per active server/branch in memory and resets the ring on a new runtime or boot. An empty series does not fall back to `main`. Omit `branch` or pass `main` for the main metrics query. Uptime is runtime information, not a sample field.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/branches/{name}/runtime` | `server:version:read` | — | `200 dict` | Isolated branch runtime status |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/run` | `server:version:commit` | `dict` (optional) | `200 dict` | Start isolated branch runtime |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/stop` | `server:version:commit` | — | `200 dict` | Stop isolated branch runtime |
| `GET` | `/api/v1/servers/{server_id}/versioning/branches/{name}/console` | `server:version:read` | — | `200 dict` | Read branch runtime console |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/console/command` | `server:version:commit` | `CommandRequest` | `200 dict` | Send command to branch runtime |
| `PUT` | `/api/v1/servers/{server_id}/versioning/branches/{name}/port-set` | `server:version:commit` | `dict` | `200 dict` | Assign explicit port set to branch |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/port-set/allocate` | `server:version:commit` | — | `200 dict` | Auto-allocate free port set for branch |
| `POST` | `/api/v1/servers/{server_id}/versioning/branches/{name}/save-data-template` | `server:version:commit` | `dict` | `201 dict` | Save branch state as data template |
| `GET` | `/api/v1/servers/{server_id}/versioning/data-templates` | `server:version:read` | — | `200 list[dict]` | List data templates |
| `POST` | `/api/v1/servers/{server_id}/versioning/data-templates` | `server:version:commit` | `dict` | `201 dict` | Create data template |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/data-templates/{template_id}` | `server:version:commit` | — | `204` | Delete data template |

### Commits, Merges, Diffs & Tags

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/commits` | `server:version:read` | — | `200 list[dict]` | List commits |
| `POST` | `/api/v1/servers/{server_id}/versioning/commits` | `server:version:commit` | `dict` | `201 dict` | Create commit |
| `POST` | `/api/v1/servers/{server_id}/versioning/commits/merge` | `server:version:commit` | `dict` | `200 dict` | Merge branches (`409 MERGE_CONFLICT` on conflict) |
| `GET` | `/api/v1/servers/{server_id}/versioning/commits/diff` | `server:version:read` | — | `200 dict` | Diff commits/branches |
| `GET` | `/api/v1/servers/{server_id}/versioning/tags` | `server:version:read` | — | `200 list[dict]` | List tags |
| `POST` | `/api/v1/servers/{server_id}/versioning/tags` | `server:version:commit` | `dict` | `201 dict` | Create tag |
| `GET` | `/api/v1/servers/{server_id}/versioning/tags/{name}` | `server:version:read` | — | `200 dict` | Get tag details |

### Filesystem Materializations & Worktrees

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/materializations` | `server:version:read` | — | `200 list[dict]` | List materializations |
| `POST` | `/api/v1/servers/{server_id}/versioning/materializations` | `server:version:commit` | `dict` | `201 dict` | Create materialization |
| `POST` | `/api/v1/servers/{server_id}/versioning/materializations/{mat_id}/edit-mode` | `server:version:commit` | `dict` | `200 dict` | Toggle edit mode |
| `GET` | `/api/v1/servers/{server_id}/versioning/materializations/{mat_id}/tree` | `server:version:read` | — | `200 dict` | Materialization file tree |
| `GET` | `/api/v1/servers/{server_id}/versioning/materializations/{mat_id}/files` | `server:version:read` | — | `200 dict` | Read materialization file |
| `PUT` | `/api/v1/servers/{server_id}/versioning/materializations/{mat_id}/files` | `server:version:commit` | `dict` | `200 dict` | Write materialization file |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/materializations/{mat_id}` | `server:version:commit` | — | `204` | Delete materialization |

### Import Review & Live Changes

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/servers/{server_id}/versioning/import-review/scan` | `server:version:read` | — | `200 dict` | Scan live changes for review |
| `POST` | `/api/v1/servers/{server_id}/versioning/import-review/auto-commit` | `server:version:commit` | `dict` | `200 dict` | Auto-commit reviewed changes |
| `POST` | `/api/v1/servers/{server_id}/versioning/import-review/{review_id}/confirm` | `server:version:commit` | — | `200 dict` | Confirm review |
| `POST` | `/api/v1/servers/{server_id}/versioning/import-review/{review_id}/dismiss` | `server:version:commit` | — | `200 dict` | Dismiss review |
| `POST` | `/api/v1/servers/{server_id}/versioning/import-review/{review_id}/revert` | `server:version:commit` | — | `200 dict` | Revert reviewed changes |

### Live Refresh, Rollback, Class-C Vault & Secrets

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/refresh` | `server:version:read` | — | `200 dict` | Get refresh/pin status |
| `GET` | `/api/v1/servers/{server_id}/versioning/refresh/preview` | `server:version:commit` | `target_main_sha` (optional) | `200 EditPreview` | Preview changes before deploying main |
| `POST` | `/api/v1/servers/{server_id}/versioning/refresh` | `server:version:commit` | `dict` (optional) | `200 dict` | Apply the reviewed files with `edit_selection`. Use `start_after_apply` to restart and `run_health_gate` to verify startup. With `background=true`, follow `operation_id` for the final outcome. |
| `POST` | `/api/v1/servers/{server_id}/versioning/refresh/release-pins` | `server:version:commit` | — | `200 dict` | Release refresh recovery pins |
| `POST` | `/api/v1/servers/{server_id}/versioning/rollback` | `server:version:commit` | `dict` | `200 dict` | Rollback to target commit/snapshot |
| `POST` | `/api/v1/servers/{server_id}/versioning/upgrade/confirm` | `server:version:commit` | `dict` | `200 dict` | Confirm staged versioning upgrade |
| `GET` | `/api/v1/servers/{server_id}/versioning/class-c/dynamic` | `server:version:read` | — | `200 dict` | Inspect Class-C dynamic state |
| `POST` | `/api/v1/servers/{server_id}/versioning/class-c/dynamic/reset` | `server:version:commit` | — | `200 dict` | Reset Class-C dynamic state |
| `GET` | `/api/v1/servers/{server_id}/versioning/class-c/snapshots` | `server:version:read` | — | `200 list[dict]` | List Class-C encrypted snapshots |
| `POST` | `/api/v1/servers/{server_id}/versioning/class-c/snapshots` | `server:version:commit` | `dict` (optional) | `201 dict` | Create Class-C encrypted snapshot |
| `POST` | `/api/v1/servers/{server_id}/versioning/class-c/snapshots/{snapshot_id}/restore` | `server:version:commit` | — | `200 dict` | Restore Class-C snapshot |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/class-c/snapshots/{snapshot_id}` | `server:version:commit` | — | `204` | Delete Class-C snapshot |
| `GET` | `/api/v1/servers/{server_id}/versioning/secrets` | `server:version:read` | — | `200 list[dict]` | List secret vault keys |
| `POST` | `/api/v1/servers/{server_id}/versioning/secrets/extract` | `server:version:commit` | `dict` | `200 dict` | Extract secrets into vault |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/secrets/{key_name}` | `server:version:commit` | — | `204` | Delete secret from vault |

### GitHub Sync

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/github` | `server:version:read` | — | `200 dict` | Get GitHub sync status |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/connect` | `server:version:commit` | `dict` | `200 dict` | Connect GitHub repository |
| `DELETE` | `/api/v1/servers/{server_id}/versioning/github` | `server:version:commit` | — | `204` | Disconnect GitHub repository |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/fetch` | `server:version:commit` | — | `200 dict` | Fetch from GitHub remote |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/push` | `server:version:commit` | — | `200 dict` | Push to GitHub remote |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/deploy-key/generate` | `server:version:commit` | — | `200 dict` | Generate SSH deploy key |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/credentials/rotate` | `server:version:commit` | `dict` | `200 dict` | Rotate GitHub credentials |
| `GET` | `/api/v1/servers/{server_id}/versioning/github/webhooks/deliveries` | `server:version:read` | — | `200 list[dict]` | List webhook deliveries |
| `POST` | `/api/v1/servers/{server_id}/versioning/github/webhooks/deliveries/{delivery_id}/redeliver` | `server:version:commit` | — | `200 dict` | Redeliver webhook event |

### Versioning Settings & Preflight

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/versioning/settings` | `server:version:read` | — | `200 dict` | Get versioning settings |
| `PUT` | `/api/v1/servers/{server_id}/versioning/settings` | `server:version:commit` | `dict` | `200 dict` | Update versioning settings |
| `GET` | `/api/v1/servers/{server_id}/versioning/preflight` | `server:version:read` | — | `200 dict` | Run versioning preflight checks |

### Modpacks, Change Version & Mode Conversion

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/servers/{server_id}/modpacks/inspect` | `server.{id}.write` | `multipart/form-data` | `200 ModpackInspectResponse` | Inspect one uploaded `.mrpack` or CurseForge `.zip`, or a Modrinth version |
| `POST` | `/api/v1/servers/{server_id}/modpacks/install` | `server.{id}.write` | `ModpackInstallRequest` (JSON) | `200` or `202 ModpackInstallResponse` | POSIX only; `202` with `async_mode: true` |
| `GET` | `/api/v1/servers/{server_id}/upgrades` | `server.{id}.view` | — | `200 list[dict]` | List Change Version upgrade plans |
| `POST` | `/api/v1/servers/{server_id}/upgrades/plan` | `server.{id}.write` | `dict` | `201 dict` | Compute Change Version upgrade plan |
| `GET` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}` | `server.{id}.view` | — | `200 dict` | Get upgrade plan details |
| `POST` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}/manual-upload` | `server.{id}.write` | `multipart/form-data` | `200 dict` | Supply manual-download mod JAR |
| `POST` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}/prepare-test` | `server.{id}.write` | Optional `PrepareUpgradeTestRequest` (JSON) | `200` or `202 PrepareUpgradeTestResponse` | Stage an upgrade in an isolated Advanced Mode test branch; `202` with `async_mode: true` |
| `POST` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}/apply` | `server.{id}.write` | Optional `ApplyUpgradeRequest` (JSON) | `200` or `202 ServerUpgradeResponse` | Apply to the selected target; `202` with `async_mode: true` |
| `POST` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}/confirm` | `server.{id}.write` | — | `200 dict` | Confirm upgrade after health gate |
| `POST` | `/api/v1/servers/{server_id}/upgrades/{upgrade_id}/rollback` | `server.{id}.write` | — | `200 dict` | Rollback upgrade |
| `GET` | `/api/v1/servers/{server_id}/p55-settings` | `server.{id}.view` | — | `200 dict` | Get modpack/upgrade policy settings |
| `PUT` | `/api/v1/servers/{server_id}/p55-settings` | `server.{id}.settings` | `dict` | `200 dict` | Update modpack/upgrade policy settings |
| `GET` | `/api/v1/servers/{server_id}/convert/preview` | `server.versioning.manage` | `direction=to-advanced` or `to-simple` | `200 EditPreview` | Preview the selected conversion |
| `POST` | `/api/v1/servers/{server_id}/convert/to-advanced` | `server.versioning.manage` | `ConvertToAdvancedRequest` | `200 ConvertToAdvancedResponse` | Apply the reviewed conversion to Advanced Mode |
| `POST` | `/api/v1/servers/{server_id}/convert/to-simple` | `server.versioning.manage` | `ConvertToSimpleRequest` | `201 ConvertToSimpleResponse` | Create a Simple Mode server using the reviewed selection, name and port |

- **Inspect:** Send exactly one of `file` or `modrinth_version_id`. If `modrinth_project_id` is supplied with a version ID, the server checks the association against Modrinth. For a remote archive, an optional `inspection_id` UUID correlates live `ModpackArchiveProgressEvent` messages on the server WebSocket channel. The event sends the UUID as lowercase hex without separators, plus `bytes_done`, `bytes_total` (which may be `null`), `speed_bps` (measured over a recent rolling window, so a stalled transfer reports `0`), `status` (`downloading`, `stalled`, or `retrying`), `retry_attempt`, and `max_retries`. A stalled archive download automatically retries with HTTP Range resume.
- **Install:** Set `async_mode: true` to return `202` with an `operation_id` while installation runs (the panel does this by default). Direct API calls default to `async_mode: false` and wait for completion. `excluded_paths` excludes archive entries by canonical relative path; `timeout_seconds` overrides the 45-minute operation timeout (60–7200 seconds).
- **Prepare test:** `force_upgrade_world` defaults to `false`. Set it to `true` with `start_test: true` (the default) to run a one-shot `--forceUpgrade` rehearsal before the test server starts. Only forward Minecraft upgrades are eligible. `force_upgrade_timeout_seconds` accepts 300–7200 seconds and defaults to 1800 when rehearsing, capped by the operation timeout.

Health Gate Check 4 (`world_nbt`) verifies world metadata (`DataVersion` in `level.dat`), not every region. Check 1 (`startup_log`) scans startup logs for chunk and region errors; `force_upgrade_world` opts into chunk conversion and a full conversion-log scan on a disposable export. See [ADR-0020](decisions/0020-opt-in-world-rehearsal-and-chunk-error-scanning.md).

`p55-settings` is the path for modpack and Change Version policy. The download-host list applies only to this server's verified downloads. `health_gate_boot_timeout_seconds` reads and updates the same server override as `startup_timeout_seconds` (30–1800 seconds). Set `startup_timeout_seconds` to `null` on the server to inherit the panel startup timeout (600 seconds by default). Startup monitoring and post-deployment boot checks use that effective value.

---

## Loader Environment Cache (LEC)

Prefix `/api/v1/lec`.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/lec/entries` | `settings:read` | — | `200 list[dict]` | List cached loaders; `used_by` includes the IDs and names of servers whose live lock or current branches reference each loader. `reference_status` is `in_use`, `orphaned` (referenced only by leftover host data from a deleted server), or `unused`; `orphan_server_ids` lists the deleted-server IDs for orphaned entries |
| `GET` | `/api/v1/lec/usage` | `settings:read` | — | `200 dict` | Files on disk: `loader_bytes`, `modpack_bytes`, `modpack_file_count`, `orphaned_server_count`, and `orphaned_bytes` (leftover per-server host data for deleted servers) |
| `POST` | `/api/v1/lec/prewarm` | `settings:write` | `dict` | `200 dict` | Prewarm loader environment cache |
| `POST` | `/api/v1/lec/gc` | `settings:write` | `scope`, `min_age_days`, optional `lec_key`, `confirm_in_use`, and `purge_orphans` | `200 dict` | Clean both caches (`all`), only `loaders`, or only `modpacks`. A loader in use by a live server can be removed only by key with explicit confirmation; an orphaned loader can be removed by key without that confirmation. With `purge_orphans`, leftover per-server host data for deleted servers is removed first, then newly unreferenced loaders and files are pruned; live servers and local snapshots keep the data they reference. Deployed files are not changed. |

Modpack cache cleanup excludes files referenced by server lockfiles, reachable Git history, and local snapshots. It also keeps files less than seven days old and files with other hard links. Cleanup is blocked while an operation is active.

---

## Activity

| Method | Path | Auth / Contract | Query params | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/servers/{server_id}/activity` | `server.{id}.view` | `limit`, `offset`, `event_type`, `from_date`, `to_date`, `branch` | `200 ServerActivityLogListResponse` | Paginated server activity; not a query API for the audit log |

---

## Operations

Prefix `/api/v1/operations`.

For non-admin/Owner callers, these guards use the operation's target server instead of checking the named global contract permission. Operations with non-server targets are admin/Owner only.

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `GET` | `/api/v1/operations` | Contract: `server:read`; runtime: admin/Owner or authenticated with server `view` filtering | — | `200 list[OperationSummaryResponse]` | Filters: `target_type`, `target_id`, `status`, `limit` (default `50`); an explicit unauthorized server target returns `403` |
| `POST` | `/api/v1/operations` | Contract: `server:write`; runtime: admin/Owner or `settings` on the target server | `CreateOperationRequest` | `202 OperationDetailResponse` | Create/enqueue operation |
| `GET` | `/api/v1/operations/{operation_id}` | Contract: `server:read`; runtime: admin/Owner or `view` on the operation's server | — | `200 OperationDetailResponse` | Get operation status & steps |
| `POST` | `/api/v1/operations/{operation_id}/cancel` | Contract: `server:write`; runtime: admin/Owner or `settings` on the operation's server | — | `202 OperationDetailResponse` | Cancel operation |
| `POST` | `/api/v1/operations/{operation_id}/retry` | Contract: `server:write`; runtime: admin/Owner or `settings` on the operation's server | — | `202 OperationDetailResponse` | Retry failed operation |

---

## Webhooks

| Method | Path | Auth / Contract | Request body | Response | Notes |
|---|---|---|---|---|---|
| `POST` | `/api/v1/webhooks/github/{server_id}` | Public (HMAC-verified) | JSON payload | `200 dict` | Receives GitHub webhook events for `server_id`; rejects non-JSON with `415` |

---

## App-level endpoints

Defined directly on `FastAPI` in `backend/app/main.py`:

| Method | Path | Auth / Visibility | Response | Notes |
|---|---|---|---|---|
| `GET` | `/health` | Public | `200 dict` | Liveness: `{"status":"ok","version":"0.1.1","database":"connected","uptime_seconds":142}` (example uptime) |
| `GET` | `/api/v1/system/connectivity` | Authenticated | `200 dict` | Host internet check: `online`, ISO `checked_at`, `latency_ms` (null offline). Cached 45 seconds; `?refresh=true` rechecks. Set `ONX_CONNECTIVITY_DISABLED=1` to suppress outbound checks and report offline. |
| `GET` | `/metrics` | Local profile: direct loopback or authenticated admin/Owner | `200 text/plain` | Prometheus metrics; not exposed on VPS |
| `GET` | `/.well-known/jwks.json` | Public | `200 dict` | JWKS for RS256 public keys |
| `GET` | `/docs` | Public contract; runtime gate below | `200 text/html` | Swagger UI |
| `GET` | `/docs/oauth2-redirect` | Public contract; runtime gate below | `200 text/html` | Swagger OAuth2 redirect helper |
| `GET` | `/redoc` | Public contract; runtime gate below | `200 text/html` | ReDoc UI |
| `GET` | `/openapi.json` | Public contract; runtime gate below | `200 dict` | OpenAPI schema |

> See [conditional visibility](#conditional-visibility-not-unconditionally-public) for the separate runtime gates.

---

## WebSocket protocol

| Method | Path | Auth / Contract |
|---|---|---|
| `POST` | `/api/v1/ws/ticket` | Same-origin browser session or proven Local Owner; returns one short-lived ticket |
| `WS` | `/ws` | Exactly `onx.v1` and `ticket.<opaque>` offered as subprotocols; server selects `onx.v1` |

- **Authentication:** Request a new ticket before each connection. It is single-use, valid for 30 seconds before admission, and bound to the exact Origin (scheme, host, port) and current session or Local authority. Do not put credentials in the URL or log subprotocol headers. Use WSS for remote panels.
- **Framing:** Client sends text JSON; server sends binary UTF-8 JSON. The outgoing serializer limits payloads to 256 KiB.
- **Limits:** 50 channel subscriptions and 50 messages per second per connection (`RATE_LIMITED` when exceeded).
- **Lifetime:** Admission does not extend browser session idle time. The socket closes when access-cookie/session validity expires, including on quiet connections, and on revocation. Reconnect with a new ticket; operation status is recovered from REST, not from a guaranteed stream replay.

### Client → server messages

| `type` | Other fields | Description |
|---|---|---|
| `ping` | `{}` | Keepalive; replies `pong` |
| `subscribe` | `{"channels":["server:abc","metrics:abc"]}` | Subscribe to authorized channels |
| `unsubscribe` | `{"channels":["metrics:abc"]}` | Unsubscribe |
| `exec_input` | `{"target_type":"server","target_id":"abc","input":"..."}` | Send input to a server (default) or a test run (`target_type: "test"`). Requires console rights and, for tests, versioning rights |
| `exec_resize` | `{"cols":120,"rows":40}` | No-op: replies `exec_resize_ack` with the dimensions (defaults `80` by `24`) but does not resize a PTY |

Unknown message types and invalid payloads return an `error` message (`UNKNOWN_TYPE`, `INVALID_PAYLOAD`, `PARSE_ERROR`).

### Server → client wire frames

| `type` | Other fields | Description |
|---|---|---|
| `pong` | `{}` | Reply to `ping` |
| `state_sync` | `{"events":[...]}` | Replay of buffered events on connect |
| `event` | `{"event":{...}}` | Domain event payload |
| `metrics_batch` | `{"server_id":"abc","samples":[...]}` | Batched metrics samples |
| `console` | `{"server_id":"abc","lines":["..."]}` or `{"test_id":"abc","lines":["..."]}` | Server or test console output |
| `exec_result` | `{"target_id":"abc","target_type":"server","output":"...","exit_code":0}` | Success; failures are `error` frames |
| `exec_resize_ack` | `{"cols":120,"rows":40}` | Echoed dimensions; no target ID |
| `error` | `{"code":"PERMISSION_DENIED","message":"..."}` | Protocol or operation error |

`state` (`server_id`, `status`) and `metrics` (`server_id`, `tps`, `players`, `ram_mb`) are serializer-only formats. The live dispatcher sends `event` for state changes and `metrics_batch` for metrics samples; clients should not expect `state` or `metrics` on the wire.

### Channels

The handshake authenticates before accepting the connection. Subscribing refreshes the database-backed user context: live memberships, server ownership (`owner_id`), capability denials, and `all_servers_access` determine scoped access. Instance admins and Owners can subscribe to all valid channels. A per-server admin, server owner, or all-server assignment alone does not confer wildcard access.

| Channel | Authorization |
|---|---|
| `server:*`, `backup:*`, `plugin:*`, `monitoring:*`, `metrics:*`, `provision:*`, `test:*`, `auth:*` | Instance admin/Owner only |
| `operation:*` | `admin:full` — instance admin/Owner only |
| `server:{server_id}` | `view` on the named server |
| `server:{server_id}:console` | `console.view` on the named server |
| `monitoring:{server_id}`, `metrics:{server_id}`, `provision:{server_id}` | `view` on the named server |
| `backup:{backup_id}` | Resolve backup to its server; require `backups.view` |
| `plugin:{plugin_id}` | Resolve plugin to its server; require `plugins.view` |
| `test:{test_id}:console`, `test:{test_id}:metrics` | Resolve test to its server; require both `versioning.view` and `console.view` |
| `operation:{operation_id}` | For non-admin/Owner, the operation must exist, target a server, and the caller must have `view` on that server |
| `user:{user_id}` | Self or instance admin/Owner |

The live admin/Owner predicate also recognizes the legacy `global.servers.manage` grant if present in the loaded permissions. A token claim alone does not confer this grant on a normal database-backed account.
