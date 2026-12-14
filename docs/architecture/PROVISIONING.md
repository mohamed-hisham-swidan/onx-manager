# Server Provisioning

## Flow

`POST /api/v1/servers` → `CreateServerHandler.handle()`:

1. Validate software/version and mode, check the required Docker provider, and choose a directory under `ONX_SERVERS_DATA_DIR` (default `data/servers`). Advanced Mode checks Git availability before workspace or database mutation.
2. Commit the initial server row and release the SQLite write lock before provisioning I/O.
3. The HTTP create route requests asynchronous provisioning: the row starts in `PROVISIONING`; the background runnable-JAR path writes `.onx-manager/server.json`, `eula.txt` and `server.properties`, downloads and validates the JAR, and reports phase/download progress. Direct synchronous callers can wait for validation and finalization. Advanced Mode initializes the repository and `main` branch (unprotected by default; branch protection is opt-in) during provisioning.
4. Installer-based Forge or NeoForge follows its tracked background installer path after commit. Creation in Advanced Mode is rejected for installer-based servers.

## Runtime Model

Servers run in Docker containers through `backend/app/modules/server/infrastructure/providers/docker.py`
(the `docker` provider is the only active local runtime). Provisioning downloads
and config files are written into the server directory, which is mounted at
`/data` in the container.

Forge and NeoForge installer execution goes through the `InstallerRunner` port. The runner uses host Java when available, or an ephemeral hardened `eclipse-temurin:21-jdk` container otherwise.

## Software Support

See the [Software Support matrix](ARCHITECTURE.md#software-support) for creation options, Change Version, and modpack formats.

The Modpack Create flow can preselect a Modrinth project/version or take a local archive. Pack selection can seed the wizard MOTD; the submitted properties remain the creation input. During pack application, a fetched Modrinth project icon can take precedence over archive artwork unless the icon path is excluded. Usable archive or provider artwork is normalized with Pillow to Minecraft's 64×64 PNG format. Treat provider art as optional; required pack files still block a usable installation when missing. See [Marketplace](plugins-and-marketplace.md).

## Forge and NeoForge Auto-Install

The panel returns the `PROVISIONING` record before the tracked background installation finishes. The installer checks available disk space (at least 4096 MB by default), resolves the loader build, downloads and runs its installer with `--installServer`, and writes `user_jvm_args.txt`. It validates the generated `libraries/.../unix_args.txt` and persists an argfile-based Java launch command by default; installer-generated launch scripts are used only with the legacy compatibility setting.

Installer text is progress evidence, not a terminal verdict. Wait for the runner result: missing result, timeout or nonzero exit fails installation, and successful exit must still be followed by launch-artifact validation.

- **Success:** the server returns to `CREATED` and can be started.
- **Nonfatal failure:** the server enters `PROVISIONING_FAILED`; the workspace is retained. Transient download and metadata failures can be retried, while installer execution errors are not marked retryable.
- **Fatal failure:** the server is marked `BROKEN` and the workspace is cleaned up. Insufficient disk space is one example.
- **Backend restart during installation:** reconciliation marks the interrupted record `BROKEN` and attempts to remove the incomplete workspace.

See [Server Lifecycle](LIFECYCLE.md) for the state machine.

## JAR Validation

Downloaded JARs are checked for a ZIP header (`PK\x03\x04`) and a minimum size of 1 MiB (64 KiB for a Fabric server JAR). Invalid downloads raise `CorruptedDownloadError`.

## Retry & Timeout

- **Timeouts:** 15 seconds to connect and 30 seconds between socket reads, with no fixed total download timeout.
- **Retries:** up to two retries on download or timeout errors, with 1- and 2-second backoff. Corrupt JARs are not retried.

For Modrinth packs, **Select** starts streaming and inspection, not installation. The selected version shows its download state while the request is active. Archive fetch uses a size-aware deadline (5-minute floor, 30-minute / 1800-second ceiling) with automatic Range resume on stalls, and the bundled Nginx proxy gives the inspection route an `1860s` read timeout (`7260s` for modpack install). Outer proxies need compatible limits. Review inspection before confirming install.

## Error Handling

Synchronous provisioning errors use compensating cleanup for the already committed record and workspace. Background errors are reported through provisioning state or operation progress; accepting creation does not mean the runtime is ready. Interrupted operations can be failed at startup without resuming work. See [Forge and NeoForge Auto-Install](#forge-and-neoforge-auto-install) and [Lifecycle](LIFECYCLE.md).

## File Layout

A server with a runnable JAR:

```text
<servers-data-dir>/<server-directory>/
├── .onx-manager/server.json
├── server.jar
├── eula.txt
└── server.properties
```

An installer-based Forge or NeoForge server:

```text
<servers-data-dir>/<server-directory>/
├── .onx-manager/server.json
├── libraries/             # Includes the loader-specific unix_args.txt
├── user_jvm_args.txt
├── eula.txt
└── server.properties
```

The integrity checker accepts the generated argfile layout without a top-level JAR. To provision an existing server, use [server import](../API.md) (`POST /api/v1/servers/import`) instead of the create endpoint.

## Key Source Files

- [`create_server.py`](../../backend/app/modules/server/application/commands/create_server.py) — create handler and background trigger
- [`jar_service.py`](../../backend/app/modules/server/application/services/jar_service.py) — JAR downloads, validation, and version resolution
- [`installer_provisioner.py`](../../backend/app/modules/server/application/services/installer_provisioner.py) — shared Forge/NeoForge installer workflow
- [`installer.py`](../../backend/app/modules/server/infrastructure/installer.py) — host and container implementations of the installer runner
- [`reconciliation.py`](../../backend/app/modules/server/application/reconciliation.py) — interrupted provisioning recovery
