"""Batch 2B regression tests for pinned-backup delete/unpin commands."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api import deps
from app.api.errors import register_error_handlers
from app.api.v1.routers.backups import router as backups_router
from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.backup.application.commands.delete_backup import (
    DeleteBackupCommand,
    DeleteBackupHandler,
)
from app.modules.backup.application.queries.get_backup import GetBackupHandler, GetBackupQuery
from app.modules.backup.application.queries.list_backups import (
    ListBackupsHandler,
    ListBackupsQuery,
)
from app.modules.backup.infrastructure.models import BackupJobModel
from app.modules.server.infrastructure.models import ServerModel
from app.modules.storage.local import LocalStorage
from app.modules.versioning.infrastructure.models import ServerUpgradeModel

_STORAGE_PATCH = "app.modules.backup.application.commands.delete_backup.build_storage_backend"


@pytest.fixture
async def api_client(event_bus: EventBus) -> AsyncClient:
    command_bus = CommandBus()
    command_bus.register(DeleteBackupCommand, DeleteBackupHandler(event_bus))
    query_bus = QueryBus()
    query_bus.register(ListBackupsQuery, ListBackupsHandler())
    query_bus.register(GetBackupQuery, GetBackupHandler())

    app = FastAPI()
    register_error_handlers(app)
    app.include_router(backups_router)

    async def _command_bus() -> CommandBus:
        return command_bus

    async def _query_bus() -> QueryBus:
        return query_bus

    async def _admin_user() -> dict[str, object]:
        return {
            "user_id": "batch2b-admin",
            "roles": ["admin"],
            "permissions": ["admin:full"],
        }

    app.dependency_overrides[deps.get_command_bus] = _command_bus
    app.dependency_overrides[deps.get_query_bus] = _query_bus
    app.dependency_overrides[deps.get_current_user] = _admin_user
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            yield client
    finally:
        app.dependency_overrides.clear()


async def _seed_server(server_id: str) -> None:
    async with database.session_factory() as session:
        session.add(
            ServerModel(
                id=server_id,
                name=f"Server {server_id}",
                minecraft_version="1.21",
            )
        )
        await session.commit()


async def _seed_backup(
    backup_id: str,
    server_id: str,
    *,
    pinned: bool,
    storage_path: str | None = None,
) -> None:
    async with database.session_factory() as session:
        session.add(
            BackupJobModel(
                id=backup_id,
                server_id=server_id,
                backup_type="full",
                status="completed",
                size_bytes=1,
                checksum="0" * 64,
                storage_path=storage_path,
                pinned=pinned,
                completed_at=datetime.now(UTC),
            )
        )
        await session.commit()


async def _seed_upgrade(
    upgrade_id: str,
    server_id: str,
    backup_id: str,
    status: str,
) -> None:
    async with database.session_factory() as session:
        session.add(
            ServerUpgradeModel(
                id=upgrade_id,
                server_id=server_id,
                kind="server_upgrade",
                mode="simple",
                status=status,
                source_mc="1.21",
                target_mc="1.21.4",
                source_loader_id="paper",
                target_loader_id="paper",
                target_loader_version="latest",
                pre_upgrade_backup_id=backup_id,
            )
        )
        await session.commit()


async def _seed_storage(tmp_path: Path, backup_id: str) -> tuple[LocalStorage, str]:
    storage = LocalStorage(str(tmp_path / "backups"))
    path = f"{backup_id}.tar.gz.enc"
    await storage.write(path, b"payload")
    return storage, path


async def _get_backup_row(backup_id: str) -> BackupJobModel | None:
    async with database.session_factory() as session:
        return await session.get(BackupJobModel, backup_id)


@pytest.mark.usefixtures("init_test_db")
class TestDeleteBackupPinningBatch2B:
    async def test_pinned_without_force_returns_409_and_keeps_row(
        self, api_client: AsyncClient, tmp_path: Path
    ) -> None:
        storage, path = await _seed_storage(tmp_path, "pin-no-force")
        await _seed_backup("pin-no-force", "srv-deleted", pinned=True, storage_path=path)

        with patch(_STORAGE_PATCH, return_value=storage) as storage_factory:
            response = await api_client.delete("/api/v1/backups/pin-no-force")

        assert response.status_code == 409
        assert response.json()["code"] == "BACKUP_PINNED"
        storage_factory.assert_not_called()
        assert await storage.exists(path)
        row = await _get_backup_row("pin-no-force")
        assert row is not None
        assert row.pinned is True

    async def test_unpin_only_releases_non_active_pin_without_deleting(
        self, api_client: AsyncClient, tmp_path: Path
    ) -> None:
        await _seed_server("srv-unpin")
        storage, path = await _seed_storage(tmp_path, "pin-unpin")
        await _seed_backup("pin-unpin", "srv-unpin", pinned=True, storage_path=path)
        await _seed_upgrade("upg-unpin-confirmed", "srv-unpin", "pin-unpin", "confirmed")

        with patch(_STORAGE_PATCH, return_value=storage) as storage_factory:
            response = await api_client.delete(
                "/api/v1/backups/pin-unpin?unpin_only=true"
            )

        assert response.status_code == 204
        storage_factory.assert_not_called()
        assert await storage.exists(path)
        row = await _get_backup_row("pin-unpin")
        assert row is not None
        assert row.pinned is False

    @pytest.mark.parametrize("upgrade_status", ["applying", "active_pinned"])
    async def test_unpin_only_blocks_active_upgrade(
        self,
        api_client: AsyncClient,
        tmp_path: Path,
        upgrade_status: str,
    ) -> None:
        backup_id = f"pin-unpin-active-{upgrade_status}"
        server_id = f"srv-unpin-active-{upgrade_status}"
        await _seed_server(server_id)
        storage, path = await _seed_storage(tmp_path, backup_id)
        await _seed_backup(backup_id, server_id, pinned=True, storage_path=path)
        await _seed_upgrade(
            f"upg-unpin-active-{upgrade_status}",
            server_id,
            backup_id,
            upgrade_status,
        )

        with patch(_STORAGE_PATCH, return_value=storage) as storage_factory:
            response = await api_client.delete(
                f"/api/v1/backups/{backup_id}?unpin_only=true"
            )

        assert response.status_code == 409
        assert response.json()["code"] == "BACKUP_PINNED"
        storage_factory.assert_not_called()
        assert await storage.exists(path)
        row = await _get_backup_row(backup_id)
        assert row is not None
        assert row.pinned is True

    @pytest.mark.parametrize(
        "stale_case",
        ["deleted_server", "confirmed_upgrade", "rolled_back_upgrade"],
    )
    async def test_force_deletes_stale_pinned_backup(
        self,
        api_client: AsyncClient,
        tmp_path: Path,
        stale_case: str,
    ) -> None:
        backup_id = f"pin-force-{stale_case}"
        server_id = f"srv-force-{stale_case}"
        storage, path = await _seed_storage(tmp_path, backup_id)
        if stale_case != "deleted_server":
            await _seed_server(server_id)
            status = "confirmed" if stale_case == "confirmed_upgrade" else "rolled_back"
            await _seed_upgrade(f"upg-force-{stale_case}", server_id, backup_id, status)
        await _seed_backup(backup_id, server_id, pinned=True, storage_path=path)

        with patch(_STORAGE_PATCH, return_value=storage):
            response = await api_client.delete(
                f"/api/v1/backups/{backup_id}?force=true"
            )

        assert response.status_code == 204
        assert not await storage.exists(path)
        assert await _get_backup_row(backup_id) is None

    @pytest.mark.parametrize("upgrade_status", ["applying", "active_pinned"])
    async def test_force_blocks_active_upgrade(
        self,
        api_client: AsyncClient,
        tmp_path: Path,
        upgrade_status: str,
    ) -> None:
        backup_id = f"pin-force-active-{upgrade_status}"
        server_id = f"srv-force-active-{upgrade_status}"
        await _seed_server(server_id)
        storage, path = await _seed_storage(tmp_path, backup_id)
        await _seed_backup(backup_id, server_id, pinned=True, storage_path=path)
        await _seed_upgrade(
            f"upg-force-active-{upgrade_status}",
            server_id,
            backup_id,
            upgrade_status,
        )

        with patch(_STORAGE_PATCH, return_value=storage) as storage_factory:
            response = await api_client.delete(
                f"/api/v1/backups/{backup_id}?force=true"
            )

        assert response.status_code == 409
        assert response.json()["code"] == "BACKUP_PINNED"
        storage_factory.assert_not_called()
        assert await storage.exists(path)
        row = await _get_backup_row(backup_id)
        assert row is not None
        assert row.pinned is True
