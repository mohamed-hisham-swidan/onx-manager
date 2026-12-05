# Plugins & Marketplace

See [API Reference](../API.md) for routes and [Software Support](ARCHITECTURE.md#software-support) for creation, Change Version, and modpack compatibility.

---

## 1. Add-on workflows

| Concept | What it does |
|---------|--------------|
| **Plugin and mod management** | Lists, enables, disables, or uninstalls add-ons on a server. |
| **Marketplace** | Browses Modrinth and installs individual plugins or mods. Server-scoped views limit results to the applicable add-on type. |
| **Install Modpack** | Inspects and installs a complete Modrinth or CurseForge archive; see the [Software Support matrix](ARCHITECTURE.md#software-support). |

---

## 2. Filesystem is the source of truth

`ReconcilePluginsHandler` (`backend/app/modules/plugin/application/commands/reconcile_plugins.py`)
makes the `plugins` DB table reflect the actual filesystem state:

- The filesystem is the source of truth. Reconciliation scans `plugins/` and
  `mods/` for `.jar` and `.jar.disabled` files, preferring the directory for
  the server's software when both contain the same add-on.
- The database keeps add-on metadata and catalog provenance.
- `GET /api/v1/servers/{server_id}/plugins` reconciles before listing: missing
  rows are created for discovered files and stale rows are pruned unless pending
  deletion.
- Plugin deletion is **deferred**: a `pending_deletion` flag is set so a
  running JVM never has its `.jar` removed out from under it; the file is
  removed on the next server start/restart.

### DB columns relevant to the plugin registry

| Column | Meaning |
|--------|---------|
| `filename` | On-disk `.jar` filename (reconciliation key) |
| `source` | Provenance, for example `detected` (found on disk), `upload`, or `modrinth` |
| `external_project_id` / `external_version_id` | Modrinth IDs for marketplace-installed plugins |
| `external_url` / `checksum` | Download URL + SHA-1/SHA-512 used at install |
| `pending_deletion` | Set by uninstall; consumed on next server start/restart |

---

## 3. Marketplace backend

### 3.1 Provider abstraction

`PluginCatalogProvider` ABC (`backend/app/modules/plugin/infrastructure/providers/base.py`)
mirrors the `StorageBackend` pattern:

| Method | Purpose |
|--------|---------|
| `search(query, limit, offset)` | Catalog search |
| `get_project(project_id)` | Project detail |
| `get_project_versions(project_id)` | All versions of a project |
| `get_version(version_id)` | Single version |
| `download(url, expected_sha1, expected_sha512)` | Download + checksum-verify |

Factory: `build_plugin_catalog_provider(name=None, settings=None)` — provider selection is
**configuration-driven** via `ONX_PLUGIN_PROVIDERS` (or legacy `MCS_PLUGIN_PROVIDERS`, default `modrinth`); a value is validated at
startup so an unknown, empty, **or multiple** configured providers fail fast.
The only registered plugin-catalog provider today is `ModrinthProvider` (`api.modrinth.com/v2`), while CurseForge modpack archives and API lookups are handled by `curseforge_adapter.py`.

### 3.2 Modrinth quirks handled

- Search hits report `project_type: "mod"` even for real plugins — the provider
  filters on `all_project_types` and uses bukkit-family loader facets
  (`bukkit`, `paper`, `purpur`, `spigot`, `folia`), not the top-level field.
- API calls and downloads retry transient failures, and downloads verify the supplied SHA-1 and SHA-512 checksums.

### 3.3 Best-version selection

`select_best_version()` (`backend/app/modules/plugin/application/services/version_selector.py`)
ranks versions for a given server:

1. **Exact game version on the native loader tier** — preferred; Paper and Purpur share a tier, as do Fabric and Quilt on Quilt.
2. **Exact game version on the nearest compatible fallback tier** — emits a `loader_fallback` notice.
3. **Closest game version on a compatible loader** — emits a `version_mismatch` warning and does not recommend Minecraft 26.x builds for older servers.

The selector returns the full ranked list for manual selection. Installation still validates loader compatibility.

### 3.4 Install flow

`InstallModrinthPluginHandler`
(`backend/app/modules/plugin/application/commands/install_modrinth_plugin.py`):

1. Resolves the server's deployment root and rejects unsupported software such as Vanilla.
2. Resolves the selected version or uses best-version selection and checks compatibility with the server's loader.
3. Downloads the primary file and verifies available checksums.
4. Writes the JAR atomically into `plugins/` or `mods/`, according to server software. A conflicting filename can return `FILE_CONFLICT`.
5. Records Modrinth provenance in the add-on registry.

### 3.5 Routes

The [API Reference](../API.md) documents the server-scoped add-on and catalog
routes (`/api/v1/servers/{server_id}/plugins`) and the global catalog
(`/api/v1/marketplace`). Server-scoped reads use `server.{id}.plugins.view`;
mutations and server-scoped catalog operations use `server.{id}.plugins`.
The global catalog uses the `plugin:manage` guard, which also permits an assigned
server administrator. See [Security](SECURITY.md) for authorization rules.

Global project versions are returned without a server-specific recommendation;
the client computes its Recommended version from the chosen server.

---

## 4. Frontend

- `PluginListPage` shows filesystem-reconciled add-ons for the selected server, with enable, disable, and uninstall actions.
- `/marketplace` provides server-independent browsing. The operator picks a compatible server at install time.
- The server-scoped Plugins and Mods views link to marketplace routes constrained to plugins and mods, respectively, and preserve server/branch context.
- Project pages show version choices and compatibility notices before installation.
