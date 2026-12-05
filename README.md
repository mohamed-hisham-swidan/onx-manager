<div align="center">

<img src="docs/assets/logo.png" alt="ONX Manager" width="64" height="64" />

# ONX Manager

**Self-hosted Minecraft server panel for Docker.**

Run Minecraft servers in containers, manage plugins, mods, and modpacks, and change server versions safely with compatibility checks and automatic rollback.

<p align="center">
  <a href="https://github.com/mohamed-hisham-swidan/onx-manager/releases"><img src="https://img.shields.io/badge/v0.1.0-0ea5e9?style=flat&logo=git&logoColor=white" alt="v0.1.0" /></a>&nbsp;&nbsp;<a href="https://github.com/mohamed-hisham-swidan/onx-manager/actions/workflows/ci-linux.yml"><img src="https://img.shields.io/github/actions/workflow/status/mohamed-hisham-swidan/onx-manager/ci-linux.yml?style=flat&logo=githubactions&logoColor=white&label=Tests" alt="Tests" /></a>&nbsp;&nbsp;<a href="#quick-start"><img src="https://img.shields.io/badge/Docker-2496ED?style=flat&logo=docker&logoColor=white" alt="Docker" /></a>&nbsp;&nbsp;<a href="LICENSE"><img src="https://img.shields.io/badge/AGPL--3.0-663399?style=flat&logo=gnu&logoColor=white" alt="AGPL-3.0" /></a>&nbsp;&nbsp;<a href="https://discord.gg/8AfQMv4CH"><img src="https://img.shields.io/badge/Discord-5865F2?style=flat&logo=discord&logoColor=white" alt="Discord" /></a>
</p>

![ONX Manager Dashboard](docs/assets/media/hero-dashboard.png)

</div>

---

## What It Does

- **Simple Mode & Git & Versioning**: Start fast in Simple Mode, or switch to Advanced Mode on Linux/macOS to test config, modpack, and plugin changes on isolated Git branches before going live.
- **Change Version with Compatibility Checks & Automatic Rollback**: Verifies Modrinth compatibility across installed plugins and mods, snapshots your server, checks boot, ping, and world health, and automatically rolls back if anything breaks.
- **Plugins, Mods & Modpacks**: Strict separation between plugin servers (Paper, Purpur, Spigot, Folia) and modded servers (Fabric, Forge, NeoForge, Quilt), with Modrinth search, dependency installs, `.mrpack` and CurseForge modpack `.zip` installation (with clean modpack replacement and content-addressed caching), offline-first mod icons, and fast app-wide search.
- **Zero-Friction Network Exposure**: Expose your server with Playit.gg, Cloudflare Tunnels, or UPnP right from the panel, with companion ports (Voice Chat, Geyser, Dynmap) and reachability checks.
- **Encrypted Backups & Web/Desktop UI**: Visual backup scheduling with local or S3 storage (AES-256-GCM) and a lightweight Electron desktop app that manages your local host or switches to a remote VPS (`Ctrl+Shift+K`).

> **Security:** Servers run in hardened non-root Docker containers with role-based access control and fail-closed credential checks before external exposure. See [Security Architecture](docs/architecture/SECURITY.md) and [SECURITY.md](SECURITY.md).

### In Action

**Live Console & Metrics**

![Live Console and Metrics](docs/assets/media/demo-console-metrics.gif)

**Change Version & Automatic Rollback**

![Change Version and Automatic Rollback](docs/assets/media/demo-safe-upgrade.gif)

**Modrinth Marketplace Install**

![Modrinth Marketplace Install](docs/assets/media/demo-modrinth-install.gif)

**Network & Public Exposure**

![Network and Public Exposure](docs/assets/media/exposure-tunnels.png)

---

## Quick Start

**Prerequisites:**
- **Docker** — Docker Engine on Linux, or **Docker Desktop** on macOS/Windows (required to run Minecraft servers).
  - **Windows:** Requires **Windows 10 22H2 (build `19045+`)** or **Windows 11 23H2 (build `22631+`)** — **Windows LTSC/LTSB** editions are unsupported by Docker Desktop. When installing Docker Desktop, keep the default **Per-user installation** (without Windows Containers), click **Skip** on Docker sign-in, and ensure **Docker Desktop is installed and currently running** (if Docker Desktop is not installed or is stopped, ONX Manager shows Docker as offline).
- **Git** — Simple Mode works without `git`; on **Linux & macOS**, **Advanced Mode (Git & Versioning)** requires `git` installed in `PATH` (`apt install git` / `xcode-select --install`). Not needed on Windows Simple Mode. Python and build dependencies are handled by the installer — see [Getting Started](docs/getting-started.md).

**Linux / macOS:**

```bash
git clone https://github.com/mohamed-hisham-swidan/onx-manager.git && cd onx-manager
./install.sh
```

**Windows (PowerShell — no Git required):**

```powershell
Invoke-WebRequest -Uri "https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/heads/master.zip" -OutFile "onx-manager.zip"
Expand-Archive -Path "onx-manager.zip" -DestinationPath "." -Force
cd onx-manager-master
powershell -ExecutionPolicy Bypass -File .\install.ps1
```

To install Docker Desktop automatically when it is missing, append `-InstallDocker`:

```powershell
powershell -ExecutionPolicy Bypass -File .\install.ps1 -InstallDocker
```

> **VPS First-Run Security:** Fresh VPS installs bind for remote access, default to invite-only **`GLOBAL`** mode, and require a time-limited **One-Time Setup Token** (valid 30 minutes, printed in `onx logs` or `docker compose logs onx-backend`) to create the first Owner account on `/setup`.

### Which install method?

| Method | Best For | Guide |
|---|---|---|
| **Native Host** (`./install.sh` / `.\install.ps1`) | Recommended for VPS & local machines (no Docker socket mounted in a container) | [Getting Started](docs/getting-started.md) |
| **Desktop App** (`.exe` / `.AppImage`) | Connects to any **Remote VPS** out of the box; **Local Mode** uses your local install | [Desktop Wrapper](desktop/README.md) |
| **Docker Compose (DooD)** | Containerized panel using `docker-compose.dood.yml` (includes Docker socket security notes) | [Deployment Guide](docs/DEPLOYMENT.md) |

> **Desktop App Note:** The standalone `.exe` / `.AppImage` connects to any **Remote VPS** right out of the box. **Local Mode** requires running the one-time `install.ps1` (Windows) or `install.sh` (Linux/macOS) setup first — if no local backend is installed yet, the launcher displays a setup card with a one-click copyable command. On Windows, `v0.1.0` binaries are unsigned, so **Windows SmartScreen** may prompt (*More info → Run anyway*).

---

## Platform Support & Roadmap

- **Linux / macOS:** Full feature set — Simple Mode + Advanced Mode (**Git & Versioning**), branch sandboxes, `.mrpack` and CurseForge `.zip` modpack installs, and **Change Version** with automatic rollback (Docker Desktop required on macOS).
- **Windows:** Runs Simple Mode natively (**Docker Desktop** must be installed and running on Windows 10 22H2 build `19045+` or Windows 11 23H2 build `22631+`; Windows LTSC/LTSB editions are unsupported). **Advanced Mode (Git & Versioning) is POSIX-only (`Linux`/`macOS`) in `v0.1.0`** — Windows Advanced Mode is planned for **`v2`**, or you can use the Desktop App as a remote client to manage a Linux VPS with full Advanced Mode.
- **Modpacks & Upcoming Milestones:** `.mrpack` and CurseForge `.zip` modpack installation works today (recommended in **Simple Mode**). Full **Modpacks + Advanced Mode support** is tentatively targeted for **`v0.1.1`**, and the broader roadmap is actively forming from post-`v0.1.0` feedback — see [Roadmap](docs/roadmap/README.md).

---

## Architecture

ONX Manager runs as a single self-contained process: a **FastAPI** backend with **SQLite** (or PostgreSQL) and an in-process task queue (no Redis), serving a **React** SPA and an optional **Electron** desktop shell.
All Minecraft servers run in isolated Docker containers managed through the host daemon.
See [Architecture Overview](docs/architecture/ARCHITECTURE.md) for the full design, directory layout, and tech stack.

---

## Development & Testing

```bash
./scripts/bootstrap && python3 launcher.py --dev
```

For manual setup, `launcher.py` options, CI quality gates, and test suites, see the [Development Guide](docs/DEVELOPMENT.md) and [Testing Guide](docs/testing.md).

---

## Documentation

Full documentation index: [docs/README.md](docs/README.md)

- [Getting Started](docs/getting-started.md) · [Deployment Guide](docs/DEPLOYMENT.md) · [Development Guide](docs/DEVELOPMENT.md)
- [Desktop Wrapper](desktop/README.md) · [API Reference](docs/API.md) · [Testing Guide](docs/testing.md)
- [Architecture](docs/architecture/ARCHITECTURE.md) · [Database](docs/architecture/DATABASE.md) · [Security](docs/architecture/SECURITY.md)
- [Contributing](CONTRIBUTING.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [Security Policy](SECURITY.md) · [Changelog](CHANGELOG.md)

## Community & Support

- **Discord:** Join the [ONX Manager Discord](https://discord.gg/8AfQMv4CH) for help, feedback, and release updates.
- **Issues & Feature Requests:** Open an issue on [GitHub Issues](https://github.com/mohamed-hisham-swidan/onx-manager/issues).
- **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md) and our [Code of Conduct](CODE_OF_CONDUCT.md).

## License

GNU AGPL-3.0-only (AGPL-3.0) — see [LICENSE](LICENSE).
