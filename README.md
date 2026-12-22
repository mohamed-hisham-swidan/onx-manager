<div align="center">

<img src="docs/assets/logo.png" alt="ONX Manager" width="64" height="64" />

# ONX Manager

**Self-hosted Minecraft server panel for Docker.**

Run Minecraft servers in containers, manage plugins, mods, and modpacks, and test server-version changes with compatibility checks and rollback tooling.

<p align="center">
  <a href="https://github.com/mohamed-hisham-swidan/onx-manager/releases"><img src="https://img.shields.io/badge/v0.1.1-0ea5e9?style=flat&logo=git&logoColor=white" alt="v0.1.1" /></a>&nbsp;&nbsp;<a href="https://github.com/mohamed-hisham-swidan/onx-manager/actions/workflows/ci-linux.yml"><img src="https://img.shields.io/github/actions/workflow/status/mohamed-hisham-swidan/onx-manager/ci-linux.yml?style=flat&logo=githubactions&logoColor=white&label=Tests" alt="Tests" /></a>&nbsp;&nbsp;<a href="#quick-start"><img src="https://img.shields.io/badge/Docker-2496ED?style=flat&logo=docker&logoColor=white" alt="Docker" /></a>&nbsp;&nbsp;<a href="LICENSE"><img src="https://img.shields.io/badge/AGPL--3.0-663399?style=flat&logo=gnu&logoColor=white" alt="AGPL-3.0" /></a>&nbsp;&nbsp;<a href="https://discord.gg/8AfQMv4CH"><img src="https://img.shields.io/badge/Discord-5865F2?style=flat&logo=discord&logoColor=white" alt="Discord" /></a>
</p>

</div>

| Feature | Linux | macOS | Windows (Native) |
|---|:---:|:---:|:---:|
| Simple Mode (Docker) & Modrinth Plugins/Mods | Supported | Supported | Supported (WSL 2) |
| Change Version, Health Gate & Rollback | Supported | Supported | Planned `v0.1.2` |
| Modpacks (Modrinth & CurseForge) | Supported | Supported | Planned `v0.1.2` |
| Advanced Mode (Git Branches & Sandboxes) | Supported | Supported | Remote VPS via Desktop App |

![ONX Manager Dashboard](docs/assets/media/a440fce1-3a6a-4eb3-97f2-84246389f339.png)

---

## What It Does

See [what changed in v0.1.1](CHANGELOG.md#011---2026-12-14), [v0.1.1 release notes & limits](docs/roadmap/v0.1.1.md), and the [v0.1.2 roadmap](docs/roadmap/v0.1.2.md).

- **Simple Mode** *(Linux, macOS, Windows WSL 2)*: Run Minecraft in hardened Docker containers with continuous crash detection, including exits outside the panel.
- **Advanced Mode** *(Linux / macOS)*: Test changes on isolated Git branches with a **Data Template** selector, live Console metrics, and restart sync for committed worktree edits without replacing the world.
- **Modpacks & Change Version** *(Linux / macOS in `v0.1.1`)*: Install Modrinth or CurseForge packs. Change Version validates [loader compatibility](docs/architecture/ARCHITECTURE.md#software-support), verifies a recovery artifact, and rolls back automatically if the five-check Health Gate fails (keep an independent backup).
- **Panel Access**: Local Zero-Login on loopback; remote sign-in requires HTTPS with cookie sessions, CSRF protection, and single-use WebSocket tickets.
- **Game Exposure**: Manage Playit, Cloudflare TCP, or UPnP (`miniupnpc`) independently of panel access. Disabling managed exposure does not unpublish Docker ports.
- **Backups & Desktop**: Schedule local or S3 backups. Run a Local Panel or connect to a Remote VPS with the [Electron app](desktop/README.md).

> **Security:** Role and credential controls do not protect host ports published directly. See [remote ingress](docs/DEPLOYMENT.md#remote-panel-ingress), the [DooD socket warning](docs/DEPLOYMENT.md#option-2-docker-compose-with-dood), and the [Security Policy](.github/SECURITY.md).

### In Action

**Live Console & Metrics, Git Branch Sandbox, Change Version & Modrinth Install**

https://github.com/user-attachments/assets/b66ca573-0d70-4e14-9c3e-f2d38620008c

**Network & Public Exposure**

![Network and Public Exposure](docs/assets/media/network-exposure.png)

---

## Quick Start

1. **Native installer (recommended).** Install and start Docker (native Docker Engine on Linux; Docker Desktop on macOS or Windows WSL 2), then use the tagged `v0.1.1` release:

   **Try it on this machine (Linux / macOS — local loopback, no HTTPS or SSH tunnel needed):**

   ```bash
   git clone --branch v0.1.1 --depth 1 https://github.com/mohamed-hisham-swidan/onx-manager.git
   cd onx-manager
   ./install.sh --mode=local && ~/.local/bin/onx open   # starts panel & opens http://127.0.0.1:8000
   ```

   **Deploy to a Linux VPS (`systemd` + setup token + [HTTPS/tunnel](docs/DEPLOYMENT.md#remote-panel-ingress)):**

   ```bash
   git clone --branch v0.1.1 --depth 1 https://github.com/mohamed-hisham-swidan/onx-manager.git
   cd onx-manager
   ./install.sh --mode=vps
   ```

   **Windows (PowerShell — Simple Mode in `v0.1.1`):**

   > **Note:** Native Windows runs **Simple Mode** only in `v0.1.1` (Change Version & Modpacks are planned for `v0.1.2`; use the Desktop App to manage a remote Linux VPS in Advanced Mode).

   Set up [Docker Desktop](docs/getting-started.md#windows-docker-desktop) first, then run this in PowerShell:

   ```powershell
   Invoke-WebRequest https://github.com/mohamed-hisham-swidan/onx-manager/archive/refs/tags/v0.1.1.zip -OutFile onx-manager.zip
   Expand-Archive onx-manager.zip -DestinationPath .
   cd onx-manager-0.1.1
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

2. **Docker Compose with DooD.** Follow the [Compose setup and socket warning](docs/DEPLOYMENT.md#option-2-docker-compose-with-dood). The Compose service name for logs is `backend` (`docker compose logs backend`; use both Compose files for DooD).

3. **Desktop App.** Download the Linux `.AppImage` or Windows `.exe` from [GitHub Releases](https://github.com/mohamed-hisham-swidan/onx-manager/releases/tag/v0.1.1) (macOS builds from source — see [desktop/README.md](desktop/README.md)) to connect to a Remote VPS or start a separately installed Local Panel.

See [Getting Started](docs/getting-started.md) for prerequisites and [Access and First Run](docs/DEPLOYMENT.md#access-and-first-run-matrix) for setup tokens, bind addresses, and panel URLs.

---

## Architecture

ONX Manager is a FastAPI modular monolith with SQLite and an in-process task queue. The native install serves the React SPA from the backend; the Electron shell is optional. Minecraft servers run in Docker containers managed by the host daemon. Stopping the panel normally leaves games running; use **Safe Drain / Stop All** for a planned game shutdown.

See [Architecture Overview](docs/architecture/ARCHITECTURE.md) for the runtime topology and module boundaries.

---

## Development & Testing

```bash
./scripts/bootstrap && backend/.venv/bin/python launcher.py --dev --profile local
```

For manual setup, `launcher.py` options, CI quality gates, and test suites, see the [Development Guide](docs/DEVELOPMENT.md) and [Testing Guide](docs/testing.md).

---

## Documentation

Full documentation index: [docs/README.md](docs/README.md)

- [Getting Started](docs/getting-started.md) · [Deployment Guide](docs/DEPLOYMENT.md) · [Development Guide](docs/DEVELOPMENT.md)
- [Desktop Wrapper](desktop/README.md) · [API Reference](docs/API.md) · [Testing Guide](docs/testing.md)
- [Architecture](docs/architecture/ARCHITECTURE.md) · [Database](docs/architecture/DATABASE.md) · [Security](docs/architecture/SECURITY.md)
- [Contributing](.github/CONTRIBUTING.md) · [Code of Conduct](.github/CODE_OF_CONDUCT.md) · [Security Policy](.github/SECURITY.md) · [Changelog](CHANGELOG.md)

## Community & Support

- **Discord:** Join the [ONX Manager Discord](https://discord.gg/8AfQMv4CH) for help, feedback, and release updates.
- **Issues & Feature Requests:** Open an issue on [GitHub Issues](https://github.com/mohamed-hisham-swidan/onx-manager/issues).
- **Contributing:** See [CONTRIBUTING.md](.github/CONTRIBUTING.md) and our [Code of Conduct](.github/CODE_OF_CONDUCT.md).

## License

GNU AGPL-3.0-only (AGPL-3.0) — see [LICENSE](LICENSE).
