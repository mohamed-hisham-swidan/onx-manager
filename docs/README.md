# Documentation Index

## Getting Started & Operations

| Document | Purpose |
|---|---|
| [Getting Started](getting-started.md) | First-run instructions for Docker Compose, `install.sh` / `install.ps1`, the Desktop app, and manual development setup. |
| [Deployment Guide](DEPLOYMENT.md) | [Access and first-run matrix](DEPLOYMENT.md#access-and-first-run-matrix), Docker Compose, DooD, bare-metal VPS `systemd`, and database compatibility. |
| [Desktop App Wrapper](../desktop/README.md) | Electron shell with Local Panel controls and Remote VPS connections. |
| [Development Guide](DEVELOPMENT.md) | Local development workflow, `launcher.py`, preflight scripts, and troubleshooting. |
| [Testing Guide](testing.md) | Backend, frontend, and desktop test suites and the six CI quality gates. |
| [REST & WebSocket API](API.md) | 218 live HTTP routes and the `/ws` WebSocket protocol. |
| [Versioning Policy](VERSIONING.md) | SemVer 2.0.0 rules, single source of truth (`0.1.0`), and fail-closed DB compatibility floor (`b1e2100000035`). |
| [Roadmap](roadmap/README.md) | Public release index and the accepted, unshipped `v0.1.1` milestone. |

---

## Architecture & Design (`architecture/` & `design/`)

| Document | Purpose |
|---|---|
| [System Architecture](architecture/ARCHITECTURE.md) | Modular monolith, 10 layered bounded contexts and 3 flat support modules, and Simple/Advanced architecture. |
| [Database Architecture](architecture/DATABASE.md) | SQLite schema, 55 Alembic revisions (head `b1e2100000035`), and the pre-backend reconciler. |
| [Security Architecture](architecture/SECURITY.md) | RS256 JWT auth, RBAC/ABAC route permissions, API keys, and path-traversal sandboxing. |
| [Frontend Architecture](architecture/FRONTEND.md) | React 19, Tailwind CSS v4, TanStack Query, Zustand, and WebSocket cache bridge. |
| [Server Provisioning](architecture/PROVISIONING.md) | Server creation engine and JAR validation. See also the [software support matrix](architecture/ARCHITECTURE.md#software-support). |
| [Server Lifecycle](architecture/LIFECYCLE.md) | Server status state machine and valid transitions. |
| [Server Providers](architecture/PROVIDERS.md) | Runtime provider architecture and the Docker-only local execution model. |
| [Plugins & Marketplace](architecture/plugins-and-marketplace.md) | Plugin lifecycle, disk reconciliation, and Modrinth catalog integration. |
| [Frontend Design System](design/README.md) | Design system index ([BRAND.md](design/BRAND.md), [TOKENS.md](design/TOKENS.md), [SKINS.md](design/SKINS.md), [PRIMITIVES.md](design/PRIMITIVES.md), [TEMPLATES.md](design/TEMPLATES.md), [MINECRAFT-FLAVOR-GUARDRAILS.md](design/MINECRAFT-FLAVOR-GUARDRAILS.md)). |

---

## Decisions, Findings & Governance (`decisions/`)

| Document | Purpose |
|---|---|
| [Architecture Decision Records](decisions/README.md) | Index of ADRs `0001`–`0023`; wave labels distinguish accepted targets from the current baseline. |
| [Contract Ownership](../contracts/README.md) | CI-enforced route inventory vs. legacy or unenforced specifications. |
| [Forensic Findings Archive](findings/README.md) | Permanent root-cause records of verified live runtime incidents. |
| [Contributing & Governance](../.github/CONTRIBUTING.md) | Development workflow, quality gates, and project decision/PR process. |
