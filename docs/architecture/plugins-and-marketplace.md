# Plugins & Marketplace

See [API Reference](../API.md) for routes and [Software Support](ARCHITECTURE.md#software-support) for creation, Change Version, and modpack compatibility.

---

## 1. Add-on workflows

| Concept | What it does |
|---------|--------------|
| **Plugin and mod management** | Lists, enables, disables, or uninstalls add-ons on a server. |
| **Marketplace** | Browses Modrinth for Plugins, Mods and Modpacks globally; server-scoped catalogs lock the applicable add-on type. JAR installation and modpack application are different workflows. |
| **Install Modpack** | Inspects and applies a Modrinth version or local Modrinth/CurseForge archive using the modpack wizard. The global Modpack card can hand a version to Create Server; installing into an existing server is available separately, including from Mods. |

---

## 2. Installed inventory: Simple and Advanced

`ReconcilePluginsHandler` (`backend/app/modules/plugin/application/commands/reconcile_plugins.py`)
makes the `plugins` DB table reflect the actual filesystem state:

- In Simple mode, reconciliation scans `plugins/` and `mods/` for `.jar` and `.jar.disabled` files, preferring the directory for the server's software when both contain the same add-on. The database keeps metadata and catalog provenance.
- Simple installed-list GET can reconcile before returning: it can create rows for discovered files and prune stale rows unless pending deletion. Simple uninstall can mark a JAR for deletion on next start/restart.
- Advanced inventory reads the selected branch's lockfile. Edits target a writable branch/worktree, not the Simple live-directory registry; protected `main` and branch operation locks restrict writes.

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
- Search supports text, one loader, one Minecraft version, type, sort and paging. Mod/pack queries also use provider server-side compatibility. Display-only category tags are not searchable facets, and upstream totals need not match post-filtered results.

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

- `PluginListPage` and `ServerModsPage` expose installed inventory and its scope-specific actions. Global routes browse without a fixed server; JAR install chooses a target. Project detail is routed, not an overlay.
- Scoped browsing requires management; routed detail admits view access even where recommendation endpoints require management. The browser keeps the branch for installed state and installation but omits it from scoped search and recommendations, although the server accepts it.
- Compatible-only currently seeds missing filter choices; explicit choices can override them. Global Modpack cards correctly take the pack-version → Create path, but routed detail can infer a pack as a mod and open the JAR installer. This does not break the separate pack wizard or every catalog install.

**D10 target, not shipped:** default scoped discovery to compatibility for the selected server **and branch**, with a visible override. Preserve branch and project type from search through detail, recommendation and submission, and never treat required pack files as optional. Global Modpacks should lead to Create Server with a separate, explicit install-into-existing-server choice.
