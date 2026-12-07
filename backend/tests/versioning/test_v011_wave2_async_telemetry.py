"""Regression coverage for the tracked v0.1.1 modpack and upgrade workflows."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from itertools import count
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Response
from pydantic import ValidationError

from app.api.v1.routers import modpacks_upgrades as router
from app.api.v1.schemas.modpacks_upgrades import ModpackInstallRequest
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.exceptions import DownloadError
from app.core.persistence.db import database
from app.modules.operations.application.services import executor as executor_module
from app.modules.operations.application.services.executor import OperationRecoveryReconciler
from app.modules.operations.application.services.operation_service import (
    OperationService,
    get_operation_service,
)
from app.modules.operations.domain.enums import OperationStatus, StepStatus
from app.modules.operations.domain.events import (
    OperationFailedEvent,
    OperationLogEvent,
    OperationStepEvent,
)
from app.modules.plugin.application.commands import reconcile_plugins
from app.modules.plugin.infrastructure.models import PluginModel
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
)
from app.modules.versioning.infrastructure import (
    curseforge_adapter,
    lec_builder,
    transfer_telemetry,
)
from app.modules.versioning.infrastructure.download_allowlist import VerifiedDownloadResult
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.models import ServerUpgradeModel
from tests.helpers import seed_server
from tests.versioning.test_upgrades import (
    _POSIX_ONLY,
    ADV_SERVER_ID,
    CF_CDN,
    MODRINTH_CDN,
    SIMPLE_SERVER_ID,
    _cf_meta,
    _CfResponse,
    _CfSession,
    _make_cf_zip_bytes,
    _make_mrpack_bytes,
    _mrpack_entry,
    _wait_for_operation,
)
from tests.versioning.test_upgrades import p55_api as upgrade_api_fixture

p55_api = upgrade_api_fixture

_SIMPLE = f"/api/v1/servers/{SIMPLE_SERVER_ID}"
_ADVANCED = f"/api/v1/servers/{ADV_SERVER_ID}"
_INSTALL_STEPS = [
    "PREPARE_PLAN",
    "DOWNLOAD_MODS",
    "FILTER_AND_RESCUE",
    "PREPARE_LOADER",
    "APPLY_AND_COMMIT",
    "FINALIZE",
]
_KEEP = "mods/keep.jar"
_EXCLUDE = "mods/exclude.jar"
_PAYLOAD = b"test-mod-bytes"
_OVERRIDE = "config/pack.toml"


class _Events(EventHandler):
    def __init__(self, bus: EventBus, *types: type[DomainEvent]) -> None:
        self.events: list[DomainEvent] = []
        for event_type in types:
            bus.subscribe(event_type.__name__, self)

    async def handle(self, event: DomainEvent) -> None:
        self.events.append(event)


async def _stage_pack(api: Any, name: str, archive: bytes) -> str:
    response = await api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files={"file": (name, archive, "application/zip")},
        headers=api.headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["staged_pack_id"]


async def _upgrade_row(upgrade_id: str) -> ServerUpgradeModel:
    async with database.session_factory() as session:
        row = await session.get(ServerUpgradeModel, upgrade_id)
        assert row is not None
        return row


def _use_offline_core_jar(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"offline-server-core"
    entry = LockfileFile(
        path="server.jar",
        sha256=api.cas.put_bytes(payload),
        size=len(payload),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )

    async def resolve_core_jar(**_kwargs: Any) -> LockfileFile:
        return entry

    monkeypatch.setattr(api.upgrade_service, "_ensure_target_server_jar", resolve_core_jar)


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["modrinth", "curseforge"])
async def test_install_reports_ordered_normalized_steps_and_byte_transfers(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    api = p55_api
    _use_offline_core_jar(api, monkeypatch)
    events = _Events(api.event_bus, OperationStepEvent)
    overrides = {_OVERRIDE: b"pack_enabled = true\n"}
    excluded_payload = b"different-file-that-must-not-be-fetched"
    excluded_url = "https://edge.forgecdn.net/files/1/3/exclude.jar"
    if source == "curseforge":
        monkeypatch.setenv("ONX_CURSEFORGE_API_KEY", "offline-fixture")
        metadata = [
            _cf_meta(100, "keep.jar", _PAYLOAD),
            _cf_meta(101, "exclude.jar", excluded_payload, download_url=excluded_url),
        ]
        cf_session = _CfSession([_CfResponse(200, {"data": metadata})])
        monkeypatch.setattr(
            router,
            "parse_curseforge_zip",
            partial(
                curseforge_adapter.parse_curseforge_zip,
                cf_http_client=cf_session,
                modrinth_client=api.fake_modrinth,
            ),
        )
        archive = _make_cf_zip_bytes(
            files=[
                {"projectID": 500, "fileID": file_id, "required": True}
                for file_id in (100, 101)
            ],
            overrides=overrides,
        )
        name, url = "pack.zip", CF_CDN
    else:
        archive = _make_mrpack_bytes(
            files=[
                _mrpack_entry(_KEEP, _PAYLOAD),
                _mrpack_entry(_EXCLUDE, excluded_payload),
            ],
            overrides=overrides,
        )
        name, url = "pack.mrpack", MODRINTH_CDN

    api.download_map[url] = _PAYLOAD
    original_download = api.upgrade_service._download_to_cas
    partial_bytes = len(_PAYLOAD) // 2
    ticks = count(start=1)
    monkeypatch.setattr(transfer_telemetry, "monotonic", lambda: next(ticks) * 0.5)

    async def stream(
        requested_url: str, cas: Any, *, on_progress: Any, **kwargs: Any
    ) -> VerifiedDownloadResult:
        assert requested_url == url
        await on_progress(partial_bytes, len(_PAYLOAD))
        await on_progress(len(_PAYLOAD), len(_PAYLOAD))
        return await original_download(requested_url, cas, **kwargs)

    async def no_loader_build(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("This install does not request or require a loader build")

    async def no_catalog_matches(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(reconcile_plugins, "batch_enrich_modrinth_metadata", no_catalog_matches)

    if source == "curseforge":
        monkeypatch.setattr(curseforge_adapter, "download_verified_to_cas", stream)
    else:
        monkeypatch.setattr(api.upgrade_service, "_download_to_cas", stream)
    await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")
    monkeypatch.setattr(api.lec_builder, "ensure_lec", no_loader_build)
    pack_id = await _stage_pack(api, name, archive)
    response = await api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": True, "excluded_paths": [_EXCLUDE]},
        headers=api.headers,
    )
    assert response.status_code == 202, response.text
    op_id = response.json()["operation_id"]
    row = await _wait_for_operation(op_id)
    assert row.status == OperationStatus.COMPLETED, row.error_message
    op = await get_operation_service(api.event_bus).get_operation(op_id)
    assert [step.step_id for step in op.steps] == _INSTALL_STEPS
    assert op.get_step("PREPARE_LOADER").status == StepStatus.SKIPPED

    steps = [
        e for e in events.events if isinstance(e, OperationStepEvent) and e.operation_id == op_id
    ]
    assert list(dict.fromkeys(e.step_id for e in steps)) == _INSTALL_STEPS
    assert [e.step_id for e in steps if e.status in ("COMPLETED", "SKIPPED")] == _INSTALL_STEPS
    for step_id in _INSTALL_STEPS:
        readings = [e.progress for e in steps if e.step_id == step_id and e.progress is not None]
        assert all(0 <= value <= 1 for value in readings)
        if step_id != "PREPARE_LOADER":
            assert readings and readings[-1] == 1
        assert readings == sorted(readings)
    samples = [
        e for e in steps if e.step_id == "DOWNLOAD_MODS" and "bytes_done" in e.context
    ]
    assert any(
        sample.progress == pytest.approx(partial_bytes / len(_PAYLOAD))
        and sample.context["bytes_done"] == partial_bytes
        and sample.context["completed_files"] == 0
        and sample.context["current_file"] == _KEEP
        and sample.context["speed_bps"] > 0
        for sample in samples
    )
    assert {
        key: samples[-1].context[key]
        for key in ("completed_files", "total_files", "cached_files", "bytes_done", "bytes_total")
    } == {
        "completed_files": 1,
        "total_files": 1,
        "cached_files": 0,
        "bytes_done": len(_PAYLOAD),
        "bytes_total": len(_PAYLOAD),
    }
    assert (api.simple_root / _KEEP).read_bytes() == _PAYLOAD
    assert not (api.simple_root / _EXCLUDE).exists()
    assert (api.simple_root / _OVERRIDE).read_bytes() == overrides[_OVERRIDE]
    lockfile = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
    assert lockfile is not None
    assert {entry.path for entry in lockfile.files} == {_KEEP, "server.jar"}

    replay = await api.client.post(
        f"{_SIMPLE}/modpacks/install", json={"staged_pack_id": pack_id}, headers=api.headers
    )
    assert replay.status_code == 409, replay.text


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_exhausted_modpack_download_fails_operation_and_cancels_sibling(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()
    stalled_url = f"{MODRINTH_CDN}?stalled"
    mirror_url = f"{MODRINTH_CDN}?mirror"

    async def download(
        url: str, _cas: Any, *, fallback_urls: tuple[str, ...] = (), **_kwargs: Any
    ) -> VerifiedDownloadResult:
        if url == stalled_url:
            assert fallback_urls == (mirror_url,)
            await sibling_started.wait()
            raise DownloadError(url, 0, "Connection or response read timed out")
        sibling_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            sibling_cancelled.set()
        raise AssertionError("sibling stream should be cancelled")

    monkeypatch.setattr(p55_api.upgrade_service, "_download_to_cas", download)
    pack_id = await _stage_pack(
        p55_api,
        "pack.mrpack",
        _make_mrpack_bytes(files=[
            {**_mrpack_entry(_KEEP, _PAYLOAD), "downloads": [stalled_url, mirror_url]},
            _mrpack_entry("mods/sibling.jar", b"a different file"),
        ]),
    )
    response = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": True},
        headers=p55_api.headers,
    )
    assert response.status_code == 202, response.text
    op_id = response.json()["operation_id"]
    row = await _wait_for_operation(op_id, timeout=2)
    assert row.status == OperationStatus.FAILED
    assert "response read timed out" in (row.error_message or "")
    assert sibling_cancelled.is_set()
    operation = await get_operation_service(p55_api.event_bus).get_operation(op_id)
    assert operation.get_step("DOWNLOAD_MODS").status == StepStatus.FAILED
    assert operation.get_step("APPLY_AND_COMMIT").status == StepStatus.PENDING
    assert (await _upgrade_row(pack_id)).status == "failed"


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [True, False], ids=["disconnect", "explicit-cancel"])
async def test_install_interruption_releases_the_server_before_live_writes(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, disconnect: bool
) -> None:
    api = p55_api
    started = asyncio.Event()
    never = asyncio.Event()

    async def paused_download(*_args: Any, **_kwargs: Any) -> VerifiedDownloadResult:
        started.set()
        await never.wait()
        raise AssertionError("The downloader should be cancelled before it can return")

    monkeypatch.setattr(api.upgrade_service, "_download_to_cas", paused_download)
    pack_id = await _stage_pack(
        api,
        "pack.mrpack",
        _make_mrpack_bytes(files=[_mrpack_entry(_KEEP, _PAYLOAD)], overrides={_OVERRIDE: b"x=1\n"}),
    )
    request = asyncio.create_task(api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": not disconnect},
        headers=api.headers,
    ))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            applying = await _upgrade_row(pack_id)
            assert applying.status == "applying"
            op_id = applying.operation_id
            assert op_id
            svc = get_operation_service(api.event_bus)
            worker = svc.executor.get_task(str(op_id))
            assert worker is not None
            if disconnect:
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await request
            else:
                accepted = await request
                assert accepted.status_code == 202, accepted.text
                assert accepted.json()["operation_id"] == op_id
                response = await api.client.post(
                    f"/api/v1/operations/{op_id}/cancel", headers=api.headers
                )
                assert response.status_code == 202, response.text
            with suppress(asyncio.CancelledError):
                await worker
    finally:
        if not request.done():
            request.cancel()
            with suppress(asyncio.CancelledError):
                await request

    op = await svc.get_operation(str(op_id))
    assert op.status == (OperationStatus.FAILED if disconnect else OperationStatus.CANCELLED)
    if disconnect:
        assert op.failure_code == "CLIENT_DISCONNECTED"
    assert not svc.executor.has_live_task(str(op_id))
    assert (await _upgrade_row(pack_id)).status != "applying"
    assert not (api.simple_root / _KEEP).exists()
    assert not (api.simple_root / _OVERRIDE).exists()


async def _seed_stale_plugin(plugin_id: str) -> None:
    async with database.session_factory() as session:
        session.add(PluginModel(
            id=plugin_id, server_id=ADV_SERVER_ID, name="Stale mod", version="0.1",
            filename="missing.jar", project_type="mod", loader="fabric",
        ))
        await session.commit()


async def _assert_plugin_removed(plugin_id: str) -> None:
    async with database.session_factory() as session:
        assert await session.get(PluginModel, plugin_id) is None


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["legacy-sync", "async"])
async def test_prepare_and_rollback_track_operations_around_advanced_live_apply(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    api = p55_api
    _use_offline_core_jar(api, monkeypatch)
    svc = get_operation_service(api.event_bus)
    lec_key = "fabric/1.21.1/0.16.5/1.0.1"
    await api.lec_builder.ensure_lec(lec_key)
    baseline = LockfileV21(
        format=2, mc="1.20.4", loader=LoaderRef(id="fabric", version="0.16.0"),
        files=(), base_overrides={},
    )
    GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, baseline)
    LockfileService(api.layout).write(ADV_SERVER_ID, baseline)
    plan = await api.client.post(
        f"{_ADVANCED}/upgrades/plan",
        json={
            "target_mc": "1.21.1",
            "target_loader_id": "fabric",
            "target_loader_version": "0.16.5",
            "target_lec_key": lec_key,
        },
        headers=api.headers,
    )
    assert plan.status_code == 201, plan.text
    upg_id = plan.json()["id"]
    path = f"{_ADVANCED}/upgrades/{upg_id}"
    options = {"async_mode": True, "timeout_seconds": 1200} if asynchronous else {}
    prepare = await api.client.post(
        f"{path}/prepare-test", json={"target_slug": "wave2", "start_test": True, **options},
        headers=api.headers,
    )
    assert prepare.status_code == (202 if asynchronous else 200), prepare.text
    if asynchronous:
        prepare_id = prepare.json()["operation_id"]
        assert (await _wait_for_operation(prepare_id)).status == OperationStatus.COMPLETED
    else:
        assert prepare.json()["upgrade"]["status"] == "testing"
        assert prepare.json()["runtime"]["branch_name"] == "upgrade-wave2"
        operations = await svc.list_operations(target_type="server", target_id=ADV_SERVER_ID)
        (prepare_id,) = [op.id for op in operations if op.type == "PREPARE_UPGRADE_TEST"]
    prepared = await svc.get_operation(prepare_id)
    assert prepared.type == "PREPARE_UPGRADE_TEST"
    assert prepared.status == OperationStatus.COMPLETED
    assert prepared.timeout_seconds == (1200 if asynchronous else 900)
    assert await svc.executor.wait_for_task(prepare_id, timeout_seconds=5)
    assert (await _upgrade_row(upg_id)).status == "testing"

    original_backup = api.backup.create_pinned_backup
    observed_backup_step: list[str | None] = []
    entered_backup = asyncio.Event()
    release_backup = asyncio.Event()

    async def observe_backup(*args: Any, **kwargs: Any) -> str:
        applying = await _upgrade_row(upg_id)
        assert applying.status == "applying"
        op = await svc.get_operation(str(applying.operation_id))
        observed_backup_step.append(op.current_step_id)
        entered_backup.set()
        await release_backup.wait()
        return await original_backup(*args, **kwargs)

    monkeypatch.setattr(api.backup, "create_pinned_backup", observe_backup)
    await _seed_stale_plugin("stale-before-apply")
    apply = await api.client.post(f"{path}/apply", json={"async_mode": True}, headers=api.headers)
    assert apply.status_code == 202, apply.text
    try:
        await asyncio.wait_for(entered_backup.wait(), timeout=5)
        concurrent_apply = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
        assert concurrent_apply.status_code == 409, concurrent_apply.text
        concurrent_rollback = await api.client.post(
            f"{path}/rollback", json={}, headers=api.headers,
        )
        assert concurrent_rollback.status_code == 409, concurrent_rollback.text
    finally:
        release_backup.set()
    applied = await _wait_for_operation(apply.json()["operation_id"])
    assert applied.status == OperationStatus.COMPLETED, applied.error_message
    assert await svc.executor.wait_for_task(applied.id, timeout_seconds=5)
    assert observed_backup_step == ["BACKUP_AND_MERGE"]
    assert (await _upgrade_row(upg_id)).status == "active_pinned"
    await _assert_plugin_removed("stale-before-apply")

    repeated_apply = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
    assert repeated_apply.status_code == 409, repeated_apply.text

    original_ready = api.runtime.ready
    readiness_probes: list[bool] = []

    def observe_readiness() -> bool:
        ready = bool(original_ready())
        readiness_probes.append(ready)
        return ready

    monkeypatch.setattr(api.runtime, "ready", observe_readiness)
    await _seed_stale_plugin("stale-before-rollback")
    rollback = await api.client.post(
        f"{path}/rollback",
        json={"run_health_gate": True, **options} if asynchronous else {},
        headers=api.headers,
    )
    assert rollback.status_code == (202 if asynchronous else 200), rollback.text
    if not asynchronous:
        assert rollback.json()["status"] == "rolled_back"
    rollback_id = rollback.json()["operation_id"]
    assert rollback_id and rollback_id != apply.json()["operation_id"]
    rolled_back = await _wait_for_operation(rollback_id)
    assert rolled_back.status == OperationStatus.COMPLETED, rolled_back.error_message
    op = await svc.get_operation(rollback_id)
    assert op.type == "ROLLBACK_UPGRADE"
    assert op.timeout_seconds == (1200 if asynchronous else 900)
    health = op.get_step("HEALTH_GATE")
    assert health is not None
    assert health.status == (
        StepStatus.COMPLETED if asynchronous else StepStatus.SKIPPED
    )
    assert readiness_probes == ([True] if asynchronous else [])
    assert (await _upgrade_row(upg_id)).status == "rolled_back"
    restored_lockfile = LockfileService(api.layout).read(ADV_SERVER_ID)
    assert restored_lockfile is not None and restored_lockfile.mc == baseline.mc
    await _assert_plugin_removed("stale-before-rollback")
    assert await svc.executor.wait_for_task(rollback_id, timeout_seconds=5)
    after_rollback = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
    assert after_rollback.status_code == 409, after_rollback.text


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout, warning", [(900, 600), (1200, 600), (300, 201), (60, 40)])
async def test_timeout_warning_and_failure_report_the_active_step(
    monkeypatch: pytest.MonkeyPatch, timeout: int, warning: int
) -> None:
    bus = EventBus()
    events = _Events(bus, OperationStepEvent, OperationLogEvent, OperationFailedEvent)
    svc = OperationService(event_bus=bus)
    calls: asyncio.Queue[tuple[float, Callable[[], None]]] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    virtual_now = 0.0
    warning_published = asyncio.Event()

    class _WarningSignal(EventHandler):
        async def handle(self, _event: DomainEvent) -> None:
            warning_published.set()

    bus.subscribe("OperationLogEvent", _WarningSignal())

    async def controlled_sleep(seconds: float) -> None:
        released = asyncio.Event()

        def release() -> None:
            nonlocal virtual_now
            virtual_now += seconds
            released.set()

        calls.put_nowait((seconds, release))
        await released.wait()

    clock_loop = SimpleNamespace(time=lambda: virtual_now, create_task=loop.create_task)
    monkeypatch.setattr(
        executor_module,
        "asyncio",
        SimpleNamespace(
            sleep=controlled_sleep,
            CancelledError=asyncio.CancelledError,
            get_running_loop=lambda: clock_loop,
            current_task=asyncio.current_task,
            create_task=asyncio.create_task,
            wait=asyncio.wait,
        ),
    )
    op = await svc.create_operation(
        type="MODPACK_INSTALL", target_type="server", target_id="timeout-regression",
        timeout_seconds=timeout,
        initial_steps=[{"step_id": "DOWNLOAD_MODS", "sequence": 1}],
    )
    await svc.start_step(op.id, "DOWNLOAD_MODS")

    async def run() -> None:
        await asyncio.Event().wait()

    response = Response()
    await router._run_upgrade_worker(svc, op, run, None, async_mode=True, response=response)
    worker = svc.executor.get_task(op.id)
    assert worker is not None
    watcher = svc.executor._timeout_watchers[op.id]
    assert watcher is not None
    try:
        async with asyncio.timeout(5):
            delay, release = await calls.get()
            assert delay == warning
            release()
            await warning_published.wait()
            delay, release = await calls.get()
            assert delay == timeout - warning
            slow = await svc.get_operation(op.id)
            assert slow.status == OperationStatus.RUNNING
            assert not worker.done()
            logs = [e for e in events.events if isinstance(e, OperationLogEvent)]
            slow_step = slow.get_step("DOWNLOAD_MODS")
            assert slow_step is not None
            assert slow_step.context["slow_warning"] is True
            assert slow_step.context["active_step_id"] == "DOWNLOAD_MODS"
            assert len(logs) == 1
            assert logs[0].level == "warning" and logs[0].step_id == "DOWNLOAD_MODS"
            assert any(
                isinstance(e, OperationStepEvent) and e.context.get("slow_warning")
                for e in events.events
            )
            release()
            await watcher
            with pytest.raises(asyncio.CancelledError):
                await worker
    finally:
        watcher.cancel()
        worker.cancel()
        await asyncio.gather(watcher, worker, return_exceptions=True)

    failed = await svc.get_operation(op.id)
    assert failed.status == OperationStatus.TIMED_OUT
    assert failed.failure_code == "OPERATION_TIMEOUT"
    failed_step = failed.get_step("DOWNLOAD_MODS")
    assert failed_step is not None and failed_step.status == StepStatus.FAILED
    assert failed_step.context["timeout_elapsed_ms"] >= 0
    failures = [e for e in events.events if isinstance(e, OperationFailedEvent)]
    assert len(failures) == 1
    assert failures[0].failed_step_id == "DOWNLOAD_MODS"
    assert str(timeout) in failures[0].error_message
    assert "DOWNLOAD_MODS" in failures[0].error_message


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", ["shutdown", "startup"])
async def test_recovery_does_not_leave_modpack_or_upgrade_applying(recover: str) -> None:
    await seed_server("recovery-regression", "Recovery regression", None)
    svc = OperationService(event_bus=EventBus())
    op = await svc.create_operation(
        type="MODPACK_INSTALL", target_type="server", target_id="recovery-regression",
        initial_steps=[{"step_id": "DOWNLOAD_MODS", "sequence": 1}],
    )
    await svc.start_step(op.id, "DOWNLOAD_MODS")
    async with database.session_factory() as session:
        session.add(ServerUpgradeModel(
            id="recovery-install", server_id="recovery-regression", kind="modpack_install",
            mode="simple", status="applying", operation_id=op.id, target_mc="1.21.1",
            target_loader_id="fabric", target_loader_version="0.16.5",
        ))
        if recover == "startup":
            session.add(ServerUpgradeModel(
                id="orphan-upgrade", server_id="recovery-regression", kind="server_upgrade",
                mode="simple", status="applying", target_mc="1.21.1", target_loader_id="fabric",
                target_loader_version="0.16.5",
            ))
        await session.commit()

    if recover == "shutdown":
        worker = asyncio.create_task(asyncio.Event().wait())
        svc.executor.register_task(op.id, worker)
        await svc.executor.shutdown(grace_seconds=1)
        expected = "SERVER_SHUTDOWN"
        assert worker.cancelled()
    else:
        await OperationRecoveryReconciler().reconcile_on_startup()
        expected = "PROCESS_TERMINATED"
        orphan = await _upgrade_row("orphan-upgrade")
        assert (orphan.status, orphan.error_code) == ("failed", expected)
    failed = await svc.get_operation(op.id)
    assert (failed.status, failed.failure_code) == (OperationStatus.FAILED, expected)
    assert failed.get_step("DOWNLOAD_MODS").status == StepStatus.FAILED
    install = await _upgrade_row("recovery-install")
    assert (install.status, install.error_code) == ("failed", expected)


@pytest.mark.parametrize("path", ["../mods/keep.jar", "/mods/keep.jar", "mods/../keep.jar"])
def test_install_rejects_unsafe_exclusions(path: str) -> None:
    with pytest.raises(ValidationError, match="excluded_paths"):
        ModpackInstallRequest(staged_pack_id="test", excluded_paths=[path])


@pytest.mark.asyncio
async def test_loader_subprocess_emits_log_before_exiting(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = asyncio.StreamReader()
    finish = asyncio.Event()
    logs: list[str] = []

    async def wait() -> int:
        stream.feed_data(b"Preparing runtime libraries\n")
        await finish.wait()
        stream.feed_data(b"Runtime libraries ready")
        stream.feed_eof()
        return 0

    async def launch(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(stdout=stream, wait=wait)

    async def log(line: str) -> None:
        logs.append(line)
        finish.set()

    monkeypatch.setattr(lec_builder.asyncio, "create_subprocess_exec", launch)
    await lec_builder._default_runner(["offline-installer"], ".", timeout=2, on_log=log)
    assert logs == ["Preparing runtime libraries", "Runtime libraries ready"]
