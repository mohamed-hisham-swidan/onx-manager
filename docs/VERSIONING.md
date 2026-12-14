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

Keep the fallback, root/frontend/desktop npm manifests and tracked lockfiles
in sync. `scripts/check-version-propagation` compares them against the backend
project version and an in-process settings API response. Electron packages get
their version from `desktop/package.json`.

## Release

Use the [release acceptance checklist](roadmap/v0.1.1.md#release-gate) before
changing versions or tagging. `scripts/release` is not that checklist:
it takes a tag as input, runs only a subset of the gates and pushes the tag
to `origin` after building. Do not run it during pre-QA.

It builds the backend image as `onx-manager:latest` and the frontend assets.
With `IMAGE_REPO` set to a registry-qualified name it tags
and pushes the backend image as `${IMAGE_REPO}:<version>`; otherwise the image
stays local. Only after the build and any image push succeed does it create an
annotated Git tag and push the tag to `origin`.

## Upgrade Compatibility

`v0.1.1` is intended as the first public release and clean installation baseline, not a supported in-place migration from the historical `v0.1.0` tag. Preserve existing data and config separately.

The [native update foundation](DEPLOYMENT.md#upgrading) separates panel preview from host apply, verifies a recovery snapshot, stages migrations and checks health before activation. Rollback refuses to discard later data. Support requires Linux and Windows rehearsal from the candidate baseline. Panel upgrades are separate from changing a Minecraft server's version.

## Database Compatibility

The minimum database revision for this `0.1.0` checkout is `b1e2100000039`, also
the current Alembic head. `RELEASE_MINIMUM_DB_REVISION` in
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