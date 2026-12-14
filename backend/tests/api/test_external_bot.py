"""External bot (Discord-style) clients: header-only auth, scoped success/denial."""

from __future__ import annotations

from typing import Any

import pytest

from app.api.v1.routers import servers as servers_router
from app.core.command_bus import CommandResult
from app.core.persistence.db import database
from tests.auth.test_api_keys import _external_bot_clients
from tests.helpers import seed_api_key


@pytest.fixture
def _command_success(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[str, str]] = []

    async def fake_handle(self: Any, server_id: str, command: str) -> CommandResult:
        _ = self
        calls.append((server_id, command))
        return CommandResult(
            success=True,
            data={"server_id": server_id, "command": command, "output": "ok"},
        )

    monkeypatch.setattr(servers_router._SendConsoleCommandImpl, "handle", fake_handle)
    return calls


def _raw(header: dict[str, str]) -> str:
    return header["Authorization"].removeprefix("Bearer ")


@pytest.mark.asyncio
class TestDiscordBotApiKey:
    async def test_bearer_and_x_api_key_scoped_success(self, tmp_path, _command_success):
        async with _external_bot_clients(tmp_path) as clients:
            _owner, external, server_id, issue, recorder = clients

            # The external client carries no browser automation surface.
            assert "origin" not in {k.lower() for k in external.headers}
            assert "cookie" not in {k.lower() for k in external.headers}
            assert "x-onx-intent" not in {k.lower() for k in external.headers}

            read_hdr, _ = await issue("bot-read", ["server:read"])
            for headers in (read_hdr, {"X-API-Key": _raw(read_hdr)}):
                listed = await external.get("/api/v1/servers", headers=headers)
                assert listed.status_code == 200
                assert any(s["server_id"] == server_id for s in listed.json())
                detail = await external.get(f"/api/v1/servers/{server_id}", headers=headers)
                assert detail.status_code == 200
                metrics = await external.get(
                    "/api/v1/monitoring/metrics", params={"server_id": server_id}, headers=headers
                )
                assert metrics.status_code == 200
                assert isinstance(metrics.json(), list)

            power_hdr, _ = await issue(
                "bot-power",
                ["server:read", "server:start", "server:stop", "server:restart", "server:write"],
            )
            for headers in (power_hdr, {"X-API-Key": _raw(power_hdr)}):
                for endpoint, expected in (
                    ("start", "running"),
                    ("stop", "stopped"),
                    ("restart", "running"),
                ):
                    res = await external.post(
                        f"/api/v1/servers/{server_id}/{endpoint}", headers=headers
                    )
                    assert res.status_code == 200, res.text
                    assert res.json()["status"] == expected

                command = await external.post(
                    f"/api/v1/servers/{server_id}/command",
                    json={"command": "list"},
                    headers=headers,
                )
                assert command.status_code == 200, command.text
                assert command.json()["output"] == "ok"

            assert recorder.calls == ["start", "stop", "restart"] * 2
            assert _command_success == [(server_id, "list")] * 2


    async def test_missing_scope_denied_without_side_effects(
        self, tmp_path, _command_success
    ):
        async with _external_bot_clients(tmp_path) as clients:
            _owner, external, server_id, issue, recorder = clients

            read_hdr, _ = await issue("bot-read-only", ["server:read"])
            for headers in (read_hdr, {"X-API-Key": _raw(read_hdr)}):
                for endpoint in ("start", "stop", "restart"):
                    res = await external.post(
                        f"/api/v1/servers/{server_id}/{endpoint}", headers=headers
                    )
                    assert res.status_code == 403
                res = await external.post(
                    f"/api/v1/servers/{server_id}/command",
                    json={"command": "list"},
                    headers=headers,
                )
                assert res.status_code == 403
            assert recorder.calls == []
            assert _command_success == []

            settings_hdr, _ = await issue("bot-settings", ["settings:read"])
            assert (await external.get("/api/v1/servers", headers=settings_hdr)).status_code == 403
            assert (
                await external.get(f"/api/v1/servers/{server_id}", headers=settings_hdr)
            ).status_code == 403
            assert (
                await external.get(
                    "/api/v1/monitoring/metrics",
                    params={"server_id": server_id},
                    headers=settings_hdr,
                )
            ).status_code == 403


    async def test_conflicting_and_empty_keys_denied(self, tmp_path):
        async with _external_bot_clients(tmp_path) as clients:
            _owner, external, server_id, issue, _recorder = clients
            read_hdr, _ = await issue("bot-conflict", ["server:read"])
            other_hdr, _ = await issue("bot-other", ["server:read"])

            both = {**read_hdr, "X-API-Key": _raw(other_hdr)}
            res = await external.get("/api/v1/servers", headers=both)
            assert res.status_code == 401

            # Legacy empty-permission key for the same owner: every lifecycle
            # surface denies it rather than inheriting owner authority.
            assert database._session_factory is not None
            async with database._session_factory() as session:
                from sqlalchemy import select

                from app.modules.auth.infrastructure.models import UserModel

                owner_id = (
                    await session.execute(
                        select(UserModel.id).where(UserModel.username == "e2eowner")
                    )
                ).scalar_one()
            empty_hdr = await seed_api_key(owner_id, [], raw_key="onx_empty_bot_key_00000001")
            for headers in (empty_hdr, {"X-API-Key": _raw(empty_hdr)}):
                assert (await external.get("/api/v1/servers", headers=headers)).status_code == 403
                assert (
                    await external.get(f"/api/v1/servers/{server_id}", headers=headers)
                ).status_code == 403
                assert (
                    await external.post(f"/api/v1/servers/{server_id}/start", headers=headers)
                ).status_code == 403
                assert (
                    await external.get(
                        "/api/v1/monitoring/metrics",
                        params={"server_id": server_id},
                        headers=headers,
                    )
                ).status_code == 403
