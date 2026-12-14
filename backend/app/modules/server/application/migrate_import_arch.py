import logging
from pathlib import Path

from app.core.config import AppSettings
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.infrastructure.repository import SQLServerRepository

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.migrate_import_arch")

MIGRATION_FLAG_KEY = "_import_arch_migrated"


async def migrate_old_import_arch(repo: ServerRepository | None = None) -> int:
    removed = 0
    if repo is None:
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            removed = await _do_migration(repo)
    else:
        removed = await _do_migration(repo)
    return removed


async def _do_migration(repo: ServerRepository) -> int:

    all_servers = await repo.list()
    new_data_dir = Path(AppSettings().servers_data_dir).resolve()

    removed = 0
    for server in all_servers:
        dep = server.deployment
        if dep is None or not dep.root_path:
            continue

        root = Path(dep.root_path).resolve()
        try:
            is_new_arch = root.is_relative_to(new_data_dir)
        except AttributeError:
            is_new_arch = str(root).startswith(str(new_data_dir))

        if is_new_arch:
            continue

        logger.warning(
            "Removing old-arch server %s (%s) — root_path=%s (outside %s)",
            server.id,
            server.name,
            root,
            new_data_dir,
        )
        # Detach remote exposure routes before the server row disappears;
        # failures never block startup (the orphan sweep retries remotely).
        try:
            from app.modules.exposure.application.commands import teardown_server_routes

            await teardown_server_routes(str(server.id))
        except Exception as exc:  # noqa: BLE001 - startup must not fail on teardown
            logger.warning(
                "Exposure teardown for old-arch server %s incomplete (continuing): %s",
                server.id,
                exc,
            )
        await repo.delete(server.id)
        removed += 1

    if removed:
        logger.info(
            "Import architecture migration: removed %d old-arch server(s). "
            "Re-import them to use the new copy-based architecture.",
            removed,
        )
    else:
        logger.info("Import architecture migration: no old-arch servers found.")

    return removed
