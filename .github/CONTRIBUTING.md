# Contributing

Thanks for your interest in contributing to ONX Manager! This guide covers the development workflow, code conventions, governance basics, and quality gates.

---

## Getting Started

1. Fork the repository and clone your fork.
2. Run `./scripts/bootstrap` from the repository root to set up the environment (venv, dependencies, migrations), or follow the [Development Guide](../docs/DEVELOPMENT.md).
3. Start the dev environment via `python3 launcher.py --dev` (or run backend `uvicorn` + frontend `npm run dev` directly).
4. Read the [System Architecture](../docs/architecture/ARCHITECTURE.md) before making cross-module changes.

---

## Code Conventions

### Python

| Requirement | Standard |
|---|---|
| Runtime | Python 3.12 (`requires-python = ">=3.12"`, launcher pins 3.12) |
| Linter | `ruff` (`0.16.0`) — zero new violations beyond baseline (`./scripts/check-ruff-baseline`) |
| Type checker | `pyright` — advisory locally (`./scripts/typecheck`) |
| Testing | `pytest` (`pytest-asyncio`) — write regression tests for fixes and new behavior |
| Logging | `structlog` / `logging` — never use `print()` in production code |
| Error handling | Catch specific exception types — never bare `try/except` |
| Configuration | Use `ConfigFactory` / `AppSettings` (`ONX_*`) — never hardcode secrets or URLs |

### TypeScript

| Requirement | Standard |
|---|---|
| Linter | `eslint` — zero errors or warnings (`npm run lint` in `frontend/`) |
| TypeScript | strict mode (`npm run typecheck`) |
| Design Tokens | Use semantic CSS tokens and `components/ui/` primitives (see the [Frontend Design System](../docs/design/README.md)) |
| Testing | `vitest` + Testing Library |

### General

- No dead code, commented-out code, or debug prints
- Respect hexagonal module boundaries (domain must never import infrastructure or API)
- Follow conventions of neighboring files and reuse existing shared utilities

---

## Git Commit Conventions

Use [Conventional Commits](https://www.conventionalcommits.org/):

```text
feat: add server backup scheduling
fix: correct token expiration check
docs: update API reference for rate limiting
refactor: extract permission evaluator
test: add audit chain verification tests
chore: update ruff configuration
```

Format: `<type>: <short description in imperative mood>`

Types: `feat`, `fix`, `docs`, `refactor`, `test`, `chore`, `perf`, `style`, `ci`

---

## Governance & Decision Process

- **Routine fixes & small features**: Open a pull request against `master` with tests and passing quality gates.
- **Significant architectural or contract changes**: Open an issue first to discuss design trade-offs. Accepted architectural decisions are documented in the [ADR index](../docs/decisions/README.md).
- **Versioning**: Public releases follow SemVer 2.0.0 (see the [Versioning Policy](../docs/VERSIONING.md)).


---

## Quality Gates

Use the [Testing Guide](../docs/testing.md) for the six repository CI gates and the backend, frontend, and desktop checks. Run the checks for the code you changed before submitting a PR.

### PR Checklist

- [ ] Relevant backend/frontend tests added and passing
- [ ] All 6 repo CI quality gates pass
- [ ] Frontend `typecheck`, `lint`, `test`, and `build` pass cleanly
- [ ] Documentation updated if API routes, env vars, or architecture changed

---

## Need Help?

- Check [Getting Started](../docs/getting-started.md) for environment setup
- Check the [Development Guide](../docs/DEVELOPMENT.md) for common workflows
- Review our [Code of Conduct](CODE_OF_CONDUCT.md) and [Security Policy](SECURITY.md)
