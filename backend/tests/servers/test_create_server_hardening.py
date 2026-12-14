"""Regression tests for Commit E:
- Non-blocking Create Server provisioning & zero SQLite write lock during JAR download
- Live JAR download progress telemetry (stage, downloaded_bytes, total_bytes, percent)
- Pre-flight `git` availability check for Advanced Mode create & Simple -> Advanced conversion
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import select

from app.api.errors import check_command_result
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.backup.application.services.conversion_service import (
    ConversionError,
    ConversionService,
)
from app.modules.backup.infrastructure.models import BackupJobModel
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.services.installer_provisioner import ProvisioningRegistry
from app.modules.server.application.services.jar_service import _ACTIVE_DOWNLOAD_CONTEXT
from app.modules.server.application.services.provisioning_telemetry import (
    ProvisioningTelemetryStore,
)
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId
from app.modules.versioning.infrastructure.git_runner import GIT_NOT_INSTALLED_MESSAGE
from tests.helpers import seed_server

pytestmark = pytest.mark.usefixtures("init_test_db")

_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Advanced Mode and native Git require a POSIX host",
)


class TestGitPreflightChecks:
    @_POSIX_ONLY
    async def test_advanced_create_rejects_missing_git_422_before_db_or_disk_mutation(
        self, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "should-not-exist"
        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(advanced_mode_enabled=True),
            ),
            patch(
                "app.modules.versioning.infrastructure.git_runner.shutil.which",
                return_value=None,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(srv_dir),
            ),
        ):
            res = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(
                    name="adv-no-git",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    mode="advanced",
                )
            )

        assert res.success is False
        assert res.error_code == "GIT_NOT_INSTALLED"
        assert res.error == GIT_NOT_INSTALLED_MESSAGE
        assert not srv_dir.exists()

        with pytest.raises(MCSError) as exc_info:
            check_command_result(res)
        assert exc_info.value.http_status == 422
        assert exc_info.value.code == "GIT_NOT_INSTALLED"

        async with database.session_factory() as session:
            assert await SQLServerRepository(session).list() == []

    @_POSIX_ONLY
    async def test_convert_simple_to_advanced_rejects_missing_git_422_before_backup(
        self, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "srv-simple"
        srv_dir.mkdir(parents=True, exist_ok=True)
        (srv_dir / "server.properties").write_text("server-port=25565\n", encoding="utf-8")
        host_state = tmp_path / "host-state"

        await seed_server("srv-conv-nogit", "Simple Server", srv_dir, port=25565)

        with (
            patch(
                "app.core.config.ConfigFactory.global_settings",
                return_value=AppSettings(
                    advanced_mode_enabled=True,
                    host_state_dir=str(host_state),
                    backup_storage_path=str(tmp_path / "backups"),
                ),
            ),
            patch(
                "app.modules.versioning.infrastructure.git_runner.shutil.which",
                return_value=None,
            ),
        ):
            layout = ensure_host_state_layout()
            service = ConversionService(layout)
            with pytest.raises(ConversionError) as exc_info:
                await service.convert_simple_to_advanced("srv-conv-nogit")

        assert exc_info.value.http_status == 422
        assert exc_info.value.code == "GIT_NOT_INSTALLED"
        assert exc_info.value.message == GIT_NOT_INSTALLED_MESSAGE

        async with database.session_factory() as session:
            backups = (await session.execute(select(BackupJobModel))).scalars().all()
            assert backups == []


class TestAsyncProvisioningAndLiveTelemetry:
    def setup_method(self) -> None:
        ProvisioningTelemetryStore.clear_all()

    def teardown_method(self) -> None:
        ProvisioningTelemetryStore.clear_all()

    async def test_async_create_releases_db_lock_and_streams_jar_progress(
        self, tmp_path: Path
    ) -> None:
        srv_dir = tmp_path / "srv-paper-live"
        download_started = asyncio.Event()
        allow_download_finish = asyncio.Event()

        downloaded = int(12.4 * 1024 * 1024)
        total = int(48.2 * 1024 * 1024)

        async def fake_download_server_jar(**kwargs: Any) -> str:
            ctx = _ACTIVE_DOWNLOAD_CONTEXT.get() or {}
            cb = ctx.get("on_progress")
            assert cb is not None, "Expected active download progress callback"
            await cb("paper-1.21.4.jar", downloaded, total, 5_000_000.0, 7.2, 1, 1)
            download_started.set()
            await allow_download_finish.wait()
            deployment = kwargs["deployment"]
            jar_file = Path(deployment.root_path) / "server.jar"
            jar_file.parent.mkdir(parents=True, exist_ok=True)
            jar_file.write_bytes(b"PK\x03\x04" + b"\x00" * 1024)
            return str(jar_file)

        with (
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                side_effect=fake_download_server_jar,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(srv_dir),
            ),
        ):
            res = await CreateServerHandler(EventBus()).handle(
                CreateServerCommand(
                    name="Paper Live",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    async_provisioning=True,
                )
            )
            assert res.success is True
            server_id = res.data["server_id"]

            # Wait until background download is actively mid-stream.
            await asyncio.wait_for(download_started.wait(), timeout=5.0)

            # Concurrent DB read must succeed immediately (no held SQLite write lock).
            async with database.session_factory() as session:
                mid_server = await SQLServerRepository(session).get(ServerId(server_id))
            assert mid_server is not None
            assert mid_server.status == ServerStatus.PROVISIONING

            # Live telemetry snapshot exposes stage, bytes, and percent mid-download.
            mid_snap = ProvisioningTelemetryStore.get_snapshot(server_id)
            assert mid_snap is not None
            assert mid_snap["status"] == "running"
            assert "Downloading Paper 1.21.4 server JAR" in mid_snap["stage"]
            assert mid_snap["downloaded_bytes"] == downloaded
            assert mid_snap["total_bytes"] == total
            assert mid_snap["active_transfer"] is not None
            assert mid_snap["active_transfer"]["downloaded_bytes"] == downloaded
            assert mid_snap["active_transfer"]["total_bytes"] == total
            assert 20 <= (mid_snap["active_transfer"]["percent"] or 0) <= 30

            # Allow download to finish and wait for background task completion.
            allow_download_finish.set()
            bg_task = ProvisioningRegistry._tasks.get(server_id)
            if bg_task is not None:
                await asyncio.wait_for(bg_task, timeout=5.0)

        async with database.session_factory() as session:
            done_server = await SQLServerRepository(session).get(ServerId(server_id))
        assert done_server is not None
        assert done_server.status == ServerStatus.CREATED

        final_snap = ProvisioningTelemetryStore.get_snapshot(server_id)
        assert final_snap is not None
        assert final_snap["status"] == "completed"
        assert final_snap["percent"] == 100
