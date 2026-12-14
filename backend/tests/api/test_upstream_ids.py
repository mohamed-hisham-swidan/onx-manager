"""Upstream identifier validation, manual-upload status, and lazy RCON publish."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.api.v1.routers.modpacks_upgrades import (
    build_p55_upgrade_health_gate,
    resolve_upgrade_manual_upload,
)
from app.api.v1.schemas.modpacks_upgrades import PlanUpgradeRequest
from app.core.exceptions import ConflictError, ValidationError
from app.core.upstream import upstream_segment
from app.modules.plugin.infrastructure.providers import modrinth as modrinth_module
from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService
from app.modules.versioning.domain.lockfile import LoaderRef
from tests.helpers import seed_server


@pytest.mark.parametrize(
    "value",
    ["abc", "A1._-xyz", "1.21.4", "0.16.0", "a" * 128, "proj-1_2.3"],
)
def test_upstream_segment_accepts_safe_ascii(value: str) -> None:
    assert upstream_segment(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        ".",
        "..",
        "a..b",
        "../etc",
        "a/b",
        "a\\b",
        "a b",
        "a%2f",
        "a\x00b",
        "a?b=1",
        "a#b",
        "caf\u00e9",
        "a" * 129,
        "a:b",
        "a@b",
    ],
)
def test_upstream_segment_rejects_unsafe(value: str) -> None:
    with pytest.raises(ValidationError):
        upstream_segment(value)


@pytest.mark.asyncio
async def test_modrinth_provider_rejects_invalid_ids_before_http() -> None:
    provider = modrinth_module.ModrinthProvider()
    calls: list[str] = []

    async def fake_get_json(path: str) -> dict[str, Any]:
        calls.append(path)
        return {}

    provider._get_json = fake_get_json  # type: ignore[method-assign]
    for bad in ("../evil", "a/b", "bad id", "a..b"):
        with pytest.raises(ValidationError):
            await provider.get_project(bad)
        with pytest.raises(ValidationError):
            await provider.get_project_versions(bad)
        with pytest.raises(ValidationError):
            await provider.get_version(bad)
    assert calls == []


def test_plan_upgrade_request_rejects_invalid_targets() -> None:
    ok = PlanUpgradeRequest(
        target_mc="1.21.4",
        target_loader_id="fabric",
        target_loader_version="0.16.0",
    )
    assert ok.target_mc == "1.21.4"
    assert ok.target_loader_version == "0.16.0"

    for kwargs in (
        {"target_mc": "../1.21", "target_loader_id": "fabric"},
        {"target_mc": "1.21 4", "target_loader_id": "fabric"},
        {"target_mc": "caf\u00e9", "target_loader_id": "fabric"},
        {
            "target_mc": "1.21.4",
            "target_loader_id": "fabric",
            "target_loader_version": "latest/../x",
        },
        {
            "target_mc": "1.21.4",
            "target_loader_id": "fabric",
            "target_loader_version": "0.16/0",
        },
    ):
        with pytest.raises(PydanticValidationError):
            PlanUpgradeRequest(**kwargs)


@pytest.mark.asyncio
async def test_upgrade_service_plan_rejects_invalid_targets_before_work() -> None:
    service = object.__new__(ModpackUpgradeService)
    with pytest.raises(ValidationError):
        await service.plan_upgrade(
            "srv-1",
            target_mc="../bad",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
        )
    with pytest.raises(ValidationError):
        await service.plan_upgrade(
            "srv-1",
            target_mc="1.21.4",
            target_loader=LoaderRef(id="fabric", version="bad/version"),
        )


class _FakeUpload:
    def __init__(self, payload: bytes = b"payload") -> None:
        self._chunks = [payload, b""]
        self.read_calls = 0

    async def read(self, _size: int = -1) -> bytes:
        self.read_calls += 1
        return self._chunks.pop(0) if self._chunks else b""


def _fake_upgrade_service(row: Any) -> Any:
    return SimpleNamespace(
        _upgrade_repo=SimpleNamespace(get=AsyncMock(return_value=row)),
        _cas=MagicMock(),
        _modrinth_client=MagicMock(),
    )


@pytest.fixture
def manual_upload_host(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests exercise status validation with a fake CAS, not host capabilities.
    monkeypatch.setattr("app.api.v1.routers.modpacks_upgrades._require_posix", lambda _msg: None)


@pytest.mark.usefixtures("manual_upload_host")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    ["completed", "failed", "applying", "cancelled", "running", "unknown_status"],
)
async def test_manual_upload_rejects_non_uploadable_statuses(status: str) -> None:
    await seed_server("srv-manual", "Manual", None)
    row = SimpleNamespace(server_id="srv-manual", status=status, kind="upgrade")
    upload = _FakeUpload()
    with pytest.raises(ConflictError):
        await resolve_upgrade_manual_upload(
            server_id="srv-manual",
            upgrade_id="up-1",
            event_bus=MagicMock(),
            upgrade_service=_fake_upgrade_service(row),
            current_user={"user_id": "u-1"},
            file=upload,  # type: ignore[arg-type]
        )
    assert upload.read_calls == 0


@pytest.mark.usefixtures("manual_upload_host")
@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["awaiting_manual_uploads", "blocked", "planned"])
async def test_manual_upload_accepts_uploadable_statuses(status: str) -> None:
    await seed_server("srv-manual-ok", "Manual Ok", None)
    # modpack_install without a plan proves the status gate passed: the next
    # validation error is about the missing plan, not a 409 conflict.
    row = SimpleNamespace(
        server_id="srv-manual-ok",
        status=status,
        kind="modpack_install",
        plan_json=None,
    )
    upload = _FakeUpload()
    with pytest.raises(ValidationError) as exc:
        await resolve_upgrade_manual_upload(
            server_id="srv-manual-ok",
            upgrade_id="up-2",
            event_bus=MagicMock(),
            upgrade_service=_fake_upgrade_service(row),
            current_user={"user_id": "u-1"},
            file=upload,  # type: ignore[arg-type]
        )
    assert "plan" in str(exc.value).lower()
    assert upload.read_calls >= 1


@pytest.mark.asyncio
async def test_lazy_rcon_publishes_client_only_after_connect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "srv-rcon"
    root.mkdir()
    (root / "server.properties").write_text(
        "enable-rcon=true\nrcon.password=test-secret\nrcon.port=25575\nserver-port=25565\n",
        encoding="utf-8",
    )

    class _FakeProc:
        returncode = 1

        async def communicate(self):
            return b"", b""

        def kill(self) -> None:
            return None

        async def wait(self) -> None:
            return None

    async def fake_exec(*_args: Any, **_kwargs: Any) -> _FakeProc:
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    attempts: list[str] = []

    class _FakeRcon:
        def __init__(self, host: str, port: int, password: str) -> None:
            _ = password
            attempts.append(f"init:{host}:{port}")

        async def connect(self) -> None:
            attempts.append("connect")
            if attempts.count("connect") == 1:
                raise RuntimeError("connection refused")

        async def send_command(self, command: str) -> str:
            return f"ran:{command}"

        async def close(self) -> None:
            return None

    monkeypatch.setattr(
        "app.modules.monitoring.infrastructure.rcon_client.AsyncRCONClient", _FakeRcon
    )

    server = SimpleNamespace(
        id="srv-rcon",
        root_path=str(root),
        port=25565,
        primary_world="world",
    )
    upgrade = SimpleNamespace(server_id="srv-rcon", target_mc="1.21.1")
    gate = build_p55_upgrade_health_gate(upgrade, server)  # type: ignore[arg-type]
    assert gate is not None
    lazy = gate._rcon_client  # noqa: SLF001
    assert lazy is not None
    assert lazy._client is None  # noqa: SLF001

    with pytest.raises(RuntimeError, match="connection refused"):
        await lazy.connect()
    assert lazy._client is None  # noqa: SLF001

    # Reconnect on demand publishes only after the successful connect.
    output = await lazy.send_command("list")
    assert output == "ran:list"
    assert lazy._client is not None  # noqa: SLF001
    assert attempts.count("connect") == 2
