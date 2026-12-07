# Contributing

Thanks for your interest in contributing to ONX Manager! This guide covers the development workflow, code conventions, governance basics, and quality gates.

---

## Getting Started

1. Fork the repository and clone your fork.
2. Follow the [Development Guide](../docs/DEVELOPMENT.md) for runtime versions, bootstrap, migrations, and the dev launcher.
3. Use the [Testing Guide](../docs/testing.md) for isolated tests and platform-specific checks.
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
- **Significant architectural or contract changes**: Open an issue first to discuss trade-offs. See the [ADR index](../docs/decisions/README.md) for accepted architectural decisions and the [contract index](../contracts/README.md) for what CI enforces.
- **Versioning**: Public releases follow SemVer 2.0.0 (see the [Versioning Policy](../docs/VERSIONING.md)).


---

## Quality Gates

Use the [Testing Guide](../docs/testing.md) for the six repository CI gates and the backend, frontend, and desktop checks. Run the checks for the code you changed before submitting a PR.

### PR Checklist

- [ ] Relevant behavioral tests pass without unexpected external HTTP or leftover timers
- [ ] Applicable [CI gates](../docs/testing.md#quality-gates) are covered and verification is recorded
- [ ] For docs-only changes, relative links, anchors and referenced facts were checked; current runtime workflows do not run on docs-only PRs
- [ ] Documentation updated if API routes, env vars, or architecture changed

---

## Need Help?

- Check [Getting Started](../docs/getting-started.md) for environment setup
- Check the [Development Guide](../docs/DEVELOPMENT.md) for common workflows
- Review our [Code of Conduct](CODE_OF_CONDUCT.md) and [Security Policy](SECURITY.md)
