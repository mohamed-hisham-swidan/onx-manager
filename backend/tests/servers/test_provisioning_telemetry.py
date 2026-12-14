from __future__ import annotations

import os
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.modules.server.application.services.forge_provisioner import ForgeProvisioner
from app.modules.server.application.services.provisioning_telemetry import (
    ProvisioningProgressTracker,
    ProvisioningTelemetryStore,
)
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.events import ForgeProvisionProgressEvent
from app.modules.server.domain.installer import (
    InstallerResult,
    InstallerRunner,
    ProgressLine,
    RunnerOutput,
)
from app.modules.server.domain.runtime_exceptions import InstallerExecutionError
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerMode,
    ServerProperties,
    ServerType,
)
from app.modules.server.infrastructure.fs import local_fs
from app.modules.server.infrastructure.installer import (
    SubprocessInstallerRunner,
    _parse_progress_line,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId


def _make_forge_server(server_dir: Path, server_id: ServerId | None = None) -> Server:
    sid = server_id or ServerId()
    server = Server.create(
        server_id=sid,
        name="ForgeTest",
        server_type=ServerType.FORGE,
        minecraft_version=MinecraftVersion.parse("1.20.1"),
        memory=MemoryAllocation(min_mb=1024, max_mb=2048),
        java_args=JavaArguments(None),
        properties=ServerProperties(port=PortNumber(25565)),
        group_id="default",
        deployment=ServerDeployment(
            location_type=LocationType.DOCKER,
            root_path=str(server_dir),
            working_directory=".",
            startup_jar="server.jar",
        ),
        runtime=RuntimeInfo(provider="docker", port=25565),
        mode=ServerMode.SIMPLE,
    )
    server.begin_provisioning()
    return server


class _CaptureHandler(EventHandler):
    def __init__(self) -> None:
        self.events: list[ForgeProvisionProgressEvent] = []

    async def handle(self, event: DomainEvent) -> None:
        if isinstance(event, ForgeProvisionProgressEvent):
            self.events.append(event)


class _ScriptedRunner(InstallerRunner):
    def __init__(
        self,
        outputs: list[RunnerOutput],
        on_finish: callable | None = None,
    ) -> None:
        self._outputs = outputs
        self._on_finish = on_finish

    async def run(
        self,
        command: str,
        *,
        timeout: float,
        cwd: str | None = None,
    ) -> AsyncGenerator[RunnerOutput, None]:
        del command, timeout
        for item in self._outputs:
            yield item
        if self._on_finish is not None and cwd is not None:
            self._on_finish(cwd)


_NOISY_BRIGADIER_LINE = (
    "Cant Find Class: "
    "com/mojang/brigadier/exceptions/Dynamic4CommandExceptionType$Function"
)


class TestInstallerOutputAndTelemetry:
    def setup_method(self) -> None:
        ProvisioningTelemetryStore.clear_all()

    def teardown_method(self) -> None:
        ProvisioningTelemetryStore.clear_all()

    def test_parse_progress_line_never_emits_terminal_stages_from_text(self) -> None:
        noisy_lines = [
            _NOISY_BRIGADIER_LINE,
            "ERROR: benign warning during remap",
            "Failed to find optional mapping",
            "Exception in optional processor",
            "Successfully downloaded minecraft server",
        ]
        for line in noisy_lines:
            stage, _pct, _msg = _parse_progress_line(line)
            assert stage not in {"failed", "timeout", "success", "completed"}

        stage, pct, _ = _parse_progress_line("Downloading libraries 42%")
        assert stage == "downloading_libraries"
        assert pct == 42

    async def test_subprocess_runner_emits_no_terminal_progress_lines(self) -> None:
        runner = SubprocessInstallerRunner()
        script = (
            "print('Downloading libraries 25%');"
            f"print({_NOISY_BRIGADIER_LINE!r});"
            "print('Error: benign diagnostic');"
            "print('Success: step finished')"
        )
        progress_lines: list[ProgressLine] = []
        results: list[InstallerResult] = []

        async for item in runner.run(f'"{sys.executable}" -c "{script}"', timeout=10.0):
            if isinstance(item, ProgressLine):
                progress_lines.append(item)
            elif isinstance(item, InstallerResult):
                results.append(item)

        assert len(results) == 1
        assert results[0].exit_code == 0
        assert results[0].timed_out is False
        assert all(
            p.stage not in {"failed", "timeout", "success", "completed"}
            for p in progress_lines
        )

    async def test_forge_provision_ignores_benign_exception_text_and_completes_cleanly(
        self, tmp_path: Path
    ) -> None:
        server = _make_forge_server(tmp_path)
        full_version = "1.20.1-47.4.0"
        unix_args_rel = f"libraries/net/minecraftforge/forge/{full_version}/unix_args.txt"
        bus = EventBus()
        capture = _CaptureHandler()
        bus.subscribe("ForgeProvisionProgressEvent", capture)
        published = capture.events

        def _create_artifacts(cwd: str) -> None:
            target = Path(cwd) / unix_args_rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("-cp forge.jar\n", encoding="utf-8")

        runner = _ScriptedRunner(
            outputs=[
                ProgressLine(
                    stage="downloading_libraries",
                    percent=20,
                    message="Downloading libraries",
                    raw_line="Downloading libraries",
                ),
                ProgressLine(
                    stage="failed",
                    percent=None,
                    message=_NOISY_BRIGADIER_LINE,
                    raw_line=_NOISY_BRIGADIER_LINE,
                ),
                ProgressLine(
                    stage="success",
                    percent=100,
                    message="Success mid-stream",
                    raw_line="Success mid-stream",
                ),
                InstallerResult(exit_code=0, output="ok", timed_out=False),
            ],
            on_finish=_create_artifacts,
        )

        provisioner = ForgeProvisioner(
            runner=runner,
            fs=local_fs,
            event_bus=bus,
            min_free_disk_mb=0,
        )

        async def _fake_download(_url: str, dest: str, **_kwargs: object) -> None:
            Path(dest).write_bytes(b"PK\x03\x04installer")

        with (
            patch(
                "app.modules.server.application.services.installer_provisioner._load_server",
                new=AsyncMock(return_value=server),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner._save_server",
                new=AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                new=AsyncMock(return_value=full_version),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner.download_installer_jar",
                new=AsyncMock(side_effect=_fake_download),
            ),
        ):
            await provisioner.provision(str(server.id), "1.20.1")

        assert len(published) >= 2
        running_events = [e for e in published if (e.snapshot or {}).get("status") == "running"]
        assert all(
            e.stage not in {"failed", "timeout", "success", "completed"}
            for e in running_events
        )
        assert published[-1].stage == "success"
        assert (published[-1].snapshot or {}).get("status") == "completed"

        final_snap = ProvisioningTelemetryStore.get_snapshot(str(server.id))
        assert final_snap is not None
        assert final_snap["status"] == "completed"

    async def test_forge_provision_nonzero_exit_fails_via_tracker_fail(
        self, tmp_path: Path
    ) -> None:
        server = _make_forge_server(tmp_path)
        full_version = "1.20.1-47.4.0"
        bus = EventBus()
        capture = _CaptureHandler()
        bus.subscribe("ForgeProvisionProgressEvent", capture)
        published = capture.events

        runner = _ScriptedRunner(
            outputs=[
                ProgressLine(
                    stage="installing_minecraft",
                    percent=40,
                    message="Installing minecraft",
                    raw_line="Installing minecraft",
                ),
                InstallerResult(exit_code=1, output="boom", timed_out=False),
            ],
        )
        provisioner = ForgeProvisioner(
            runner=runner,
            fs=local_fs,
            event_bus=bus,
            min_free_disk_mb=0,
        )

        async def _fake_download(_url: str, dest: str, **_kwargs: object) -> None:
            Path(dest).write_bytes(b"PK\x03\x04installer")

        with (
            patch(
                "app.modules.server.application.services.installer_provisioner._load_server",
                new=AsyncMock(return_value=server),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner._save_server",
                new=AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                new=AsyncMock(return_value=full_version),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner.download_installer_jar",
                new=AsyncMock(side_effect=_fake_download),
            ),
            pytest.raises(InstallerExecutionError),
        ):
            await provisioner.provision(str(server.id), "1.20.1")

        assert server.status == ServerStatus.PROVISIONING_FAILED
        assert published[-1].stage == "failed"
        assert (published[-1].snapshot or {}).get("status") == "failed"
        final_snap = ProvisioningTelemetryStore.get_snapshot(str(server.id))
        assert final_snap is not None
        assert final_snap["status"] == "failed"
        assert "exited with code 1" in (final_snap.get("error") or "")

    async def test_forge_provision_zero_exit_missing_artifacts_fails_via_tracker_fail(
        self, tmp_path: Path
    ) -> None:
        server = _make_forge_server(tmp_path)
        full_version = "1.20.1-47.4.0"
        bus = EventBus()
        capture = _CaptureHandler()
        bus.subscribe("ForgeProvisionProgressEvent", capture)
        published = capture.events

        runner = _ScriptedRunner(
            outputs=[InstallerResult(exit_code=0, output="done", timed_out=False)],
        )
        provisioner = ForgeProvisioner(
            runner=runner,
            fs=local_fs,
            event_bus=bus,
            min_free_disk_mb=0,
        )

        async def _fake_download(_url: str, dest: str, **_kwargs: object) -> None:
            Path(dest).write_bytes(b"PK\x03\x04installer")

        with (
            patch(
                "app.modules.server.application.services.installer_provisioner._load_server",
                new=AsyncMock(return_value=server),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner._save_server",
                new=AsyncMock(),
            ),
            patch(
                "app.modules.server.application.services.forge_provisioner.resolve_forge_build",
                new=AsyncMock(return_value=full_version),
            ),
            patch(
                "app.modules.server.application.services.installer_provisioner.download_installer_jar",
                new=AsyncMock(side_effect=_fake_download),
            ),
            pytest.raises(InstallerExecutionError),
        ):
            await provisioner.provision(str(server.id), "1.20.1")

        assert server.status == ServerStatus.PROVISIONING_FAILED
        assert published[-1].stage == "failed"
        assert (published[-1].snapshot or {}).get("status") == "failed"
        final_snap = ProvisioningTelemetryStore.get_snapshot(str(server.id))
        assert final_snap is not None
        assert final_snap["status"] == "failed"
        assert "unix_args.txt" in (final_snap.get("error") or "")

    async def test_retired_create_tracker_cannot_overwrite_worker_and_revisions_are_monotonic(
        self,
    ) -> None:
        sid = str(ServerId())
        create_tracker = ProvisioningProgressTracker(
            server_id=sid,
            server_name="ForgeTest",
            server_type="forge",
            minecraft_version="1.20.1",
        )
        await create_tracker.start_step("prepare_workspace", "Preparing...")
        await create_tracker.complete_step("prepare_workspace", detail="Done")
        snap_before_retire = ProvisioningTelemetryStore.get_snapshot(sid)
        assert snap_before_retire is not None
        rev_before = snap_before_retire["revision"]
        assert rev_before >= 3
        assert snap_before_retire["attempt"] == 1

        # Retire create tracker before dispatching background worker
        create_tracker.retire()

        worker_tracker = ProvisioningProgressTracker(
            server_id=sid,
            server_name="ForgeTest",
            server_type="forge",
            minecraft_version="1.20.1",
        )
        await worker_tracker.start_step("verify_and_install", "Running Forge installer...")
        worker_snap = ProvisioningTelemetryStore.get_snapshot(sid)
        assert worker_snap is not None
        assert worker_snap["revision"] > rev_before
        assert worker_snap["current_step_id"] == "verify_and_install"

        # Calling snapshot() or add_activity() on the retired tracker must not overwrite store
        create_tracker.add_activity("Stale create activity")
        returned_snap = create_tracker.snapshot()
        stored_snap = ProvisioningTelemetryStore.get_snapshot(sid)
        assert stored_snap is not None
        assert stored_snap["revision"] == worker_snap["revision"]
        assert stored_snap["current_step_id"] == "verify_and_install"
        assert returned_snap["revision"] == worker_snap["revision"]

        # Fail attempt 1, then start a retry attempt (attempt 2)
        failed_snap = await worker_tracker.fail("Installer failed")
        assert failed_snap["status"] == "failed"
        assert failed_snap["attempt"] == 1
        assert failed_snap["revision"] > worker_snap["revision"]

        ProvisioningProgressTracker(
            server_id=sid,
            server_name="ForgeTest",
            server_type="forge",
            minecraft_version="1.20.1",
            new_attempt=True,
        )
        retry_snap = ProvisioningTelemetryStore.get_snapshot(sid)
        assert retry_snap is not None
        assert retry_snap["status"] == "running"
        assert retry_snap["attempt"] == 2
        assert retry_snap["revision"] > failed_snap["revision"]
        assert os.path.basename(__file__) == "test_provisioning_telemetry.py"
