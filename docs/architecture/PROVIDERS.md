# Server Provider Architecture & Runtime Drivers

**Provider Interface:** `ServerProvider` (`backend/app/modules/server/infrastructure/providers/base.py`)

---

## 1. Provider Strategy Overview

The server manager abstracts Minecraft runtime management behind the `ServerProvider` interface:

| Provider Class | Status | Target Environment | Process Isolation Model |
|---|---|---|---|
| **`DockerProvider`** | **Active local runtime** | Docker daemon | Hardened containers (`--cap-drop=ALL`, `no-new-privileges`, non-root `--user`, `--pids-limit=2048`), bridge networking, native and DooD deployments. |

> **Docker-Only Runtime:** Legacy host-process providers (`LocalLinuxProvider` / tmux and `LocalWindowsProvider`) were removed; existing local servers migrate via Docker migration tooling (`backend/app/modules/server/application/services/docker_migration.py`).

The game process runs with a non-root UID/GID and a data-only bind at `/data`. Main companion publications use the registered port on both sides, with the specified protocol. Changing these bindings requires container recreation on start or restart. A non-main runtime uses its own port set, not a copy of main’s registered UDP bindings. [UDP remapping](../roadmap/v0.1.2.md#bedrock-and-voice-chat) is planned.

---

## 2. `DockerProvider` Implementation Details

Location: `backend/app/modules/server/infrastructure/providers/docker.py`

- **Execution Driver:** Launches Minecraft servers inside isolated Docker containers via
  tokenized subprocess calls (`asyncio.create_subprocess_exec`). Backend image packages
  the official standalone static Docker CLI (`docker:27.5.1-cli`).
- **Filesystem & Volume Model:**
  - Mounts entire server directory directly to `/data` (`-v {server_dir}:/data -w /data`).
  - `normalize_host_path` standardizes POSIX and Windows paths (drive letters, forward slashes).
  - Translates user UID/GID on Linux to avoid root permission lockouts on host files.
- **Bridge Network Model, Security & Dynamic IP Resolution:**
  - Native installs default to Docker's `bridge` network. The DooD Compose override sets
    `ONX_DOCKER_NETWORK` to `onx-dood` by default and attaches the panel to that same
    network. Set `ONX_DOCKER_NETWORK` to use a different network.
  - Game ports are published to the configured host bind address. The published
    host RCON port always binds to `127.0.0.1`, independently of the game-port bind address.
  - Docker inspect supplies the live container IP, preferring the configured network.
- **Dynamic Java Base Image Selection:**
  - By default, `resolve_docker_image()` selects an `eclipse-temurin` tag based on the Minecraft version:
    - Minecraft 1.16.5 and earlier: Java 8.
    - Minecraft 1.17 through 1.20.4: Java 17.
    - Minecraft 1.x from 1.20.5 onward, and Minecraft majors 2 through 25 inclusive: Java 21.
    - Minecraft 26.0 and later: Java 25.
  - An explicit image or Java major overrides the version-based selection.
- **Crash Diagnostics & Exit Code Mapping:**
  - `status()` inspects the container state, exit code, and OOM flag. An exited container
    with code `0`, `137`, or `143` is classified as `STOPPED` unless Docker reports an
    OOM kill; other exit codes and OOM kills are classified as `ERROR`. This is a
    provider runtime status, not an application `ServerStatus`.
  - At backend startup, reconciliation marks a server in `STARTING` or `RUNNING`
    as `CRASHED` if its runtime is no longer running. `STOPPING` does not follow
    that crash transition: reconciliation keeps it unchanged when the runtime
    status is unconfirmed, marks it `STOPPED` when the provider confirms a stop
    for a recorded handle, or returns it to `RUNNING` if the runtime is still running.
    Supervision can also classify an unexpected exit as a crash even when the
    provider reports `STOPPED`. See [Server Lifecycle](LIFECYCLE.md).
  - Dead container collisions are automatically pruned via `docker rm -f` during startup retries.
- **Broadened Container Destruction & Orphan Prevention:**
  - `destroy()` removes containers matching container name, legacy name, server ID labels (`com.onxmanager.server-id` and legacy `com.mcsmanager.server-id`), and host volume bind mounts (`--filter volume={host_mount}`) to prevent orphaned containers upon server deletion or reconciliation cleanup.
- **RCON Transport:**
  - In DooD, the panel connects directly to the inspected container IP and its internal
    RCON port (normally `25575`). On a native install, or when no usable container IP
    is available, the target is `127.0.0.1` and the mapped host RCON port.
  - Pure-Python asynchronous `PersistentRCONClient` cached per `server_id` in `DockerProvider._rcon_clients` (reused across console commands with credential-change invalidation and clean teardown on `start` recreation, `stop`, `destroy`, and `_evict_rcon_state`; zero `docker exec rcon-cli` fallback).
- **Windows WSL2 Backend Policy:**
  - Enforces Linux container mode under WSL2 backend with actionable diagnostic error messages.
- **Docker-outside-of-Docker (DooD) Support:**
  - Enable DooD with the opt-in `docker-compose.dood.yml` override, which mounts
    the host socket (`/var/run/docker.sock`).
  - `resolve_host_mount_path` translates container-internal `/app/data/servers` paths to
    host-side paths using `ONX_HOST_DATA_DIR` environment variable for sibling mounts.

See the [access and first-run matrix](../DEPLOYMENT.md#access-and-first-run-matrix) for deployment choices.

## Panel Shutdown and Orphan Handling

Panel shutdown leaves games running; startup checks ownership before reattaching supervision. **Safe Drain / Stop All** is an Owner action with a target preview and per-server results. The inactive SSH provider was removed; legacy `tmux` and `/proc` checks still identify owned processes. Do not blanket-prune Docker resources or treat a diagnostic report as deletion authorization.
