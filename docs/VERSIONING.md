# ONX Manager — Versioning Strategy

## Application and API Versions

ONX Manager uses [Semantic Versioning 2.0.0](https://semver.org/). The application
version is `0.1.0`; `0.y.z` denotes initial development and carries no guarantee
of a stable public API. For a stable `MAJOR.MINOR.PATCH` release, increment
major for incompatible API changes, minor for backward-compatible features,
and patch for backward-compatible fixes. Use suffixes such as `-rc.1` for
prereleases.

The REST prefix `/api/v1` is the API contract version, not the application
version. A release does not change that prefix. Version the API separately
when deliberately introducing an incompatible API contract. The WebSocket
endpoint is `/ws`.

## Version Propagation

The canonical application version is `[project].version` in
`backend/pyproject.toml`. `get_app_version()` in `backend/app/core/version.py`
reads it first, then falls back to installed package metadata and finally
`_FALLBACK_VERSION`. App settings, OpenAPI metadata, `/health`, and the
settings API use that resolver. The frontend Settings page reads `version`
from `GET /api/v1/settings`, not from frontend package metadata.

When bumping the version, keep the fallback and the frontend `package.json`
and `package-lock.json` version metadata in sync. `scripts/check-version-propagation`
compares `pyproject.toml`, `frontend/package.json`, and an in-process settings
API response; it does not check the lockfile independently.

## Release

Run `./scripts/release v0.1.0` with release dependencies installed, once the
version changes are committed. The script rejects tracked uncommitted changes
and uses its argument as the tag; it neither bumps versions nor checks that
the tag matches the package version.

The script runs `scripts/check` (backend Ruff baseline, Pyright, and backend
tests), then `check-version-propagation`, `check-db-revision`, and
`check-stray-db` from `scripts/`. Pyright is advisory for CI and merges, but
a Pyright failure stops `scripts/check` and thus the release. The release
script does not run `check-route-contract`, `check-ps1-bom`, or frontend or
desktop tests.

It builds the backend image as `onx-manager:latest` and the frontend assets.
With `IMAGE_REPO` set to a registry-qualified name it tags
and pushes the backend image as `${IMAGE_REPO}:<version>`; otherwise the image
stays local. Only after the build and any image push succeed does it create an
annotated Git tag and push the tag to `origin`.

## Upgrade Compatibility

The published `v0.1.0` installers and the current branch's `onx update` are not a safe release-upgrade mechanism. `v0.1.1` is planned as the first public release and a clean installation baseline, not a supported in-place migration from `v0.1.0`. Preserve existing data and config separately; do not point a clean installation at an existing database expecting a compatibility guarantee.

The `/update` foundation for safe release upgrades and rollback starts at `v0.1.1`; it is planned, not shipped. The release workflow must preflight the target, preserve a recoverable copy of the database, config/keys and server data, apply migrations and verify health, with a documented recovery path on failure. The current [deployment commands](DEPLOYMENT.md#upgrading) do not provide these guarantees. This panel upgrade policy is separate from changing a Minecraft server's version.

## Database Compatibility

The minimum database revision for `0.1.0` is `b1e2100000035`, also the current
Alembic head. `RELEASE_MINIMUM_DB_REVISION` in
`backend/app/core/persistence/db_revision.py` is the runtime declaration. The
application checks the live revision against migration ancestry, not textual
ordering. It accepts the floor or a compatible descendant and refuses startup
for a missing, unknown, older, or incompatible revision. The CI gate
`scripts/check-db-revision` separately requires the sole migration head to
equal the release floor.

Python application startup does not run migrations. The native installers and
the backend container startup command run `alembic upgrade head` before the
app starts; on manual deployments, apply it explicitly before starting the
app. See [Deployment](DEPLOYMENT.md) and the [database guide](architecture/DATABASE.md).