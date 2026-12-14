"""Server network isolation: owner/admin-only endpoints, audit trail,
force-stop verification, and server-only all-branch route teardown.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.api.v1.routers.servers import _require_isolation_role
from app.core.command_bus import CommandResult
from app.core.exceptions import ConflictError, NotFoundError, PermissionDenied
from app.core.persistence.db import database
from app.core.persistence.unit_of_work import UnitOfWork
from app.modules.auth.infrastructure.audit import AuditLogger, AuditLogModel
from app.modules.exposure.application import commands as exposure_commands
from app.modules.exposure.application import isolation as isolation_mod
from app.modules.exposure.application.commands import (
    TEARDOWN_PENDING,
    isolate_server_routes,
    routes_detached,
)
from app.modules.exposure.domain.aggregate import ServerExposure, ServerExposureTarget
from app.modules.exposure.domain.value_objects import (
    DesiredState,
    ExposureMethod,
    ExposureStatus,
    ServiceType,
    TargetProtocol,
)
from app.modules.exposure.infrastructure.repository import SQLServerExposureRepository
from app.modules.exposure.infrastructure.upnp import AsyncUPnPService
from app.modules.server.application.commands.stop_server import StopServerCommand
from app.modules.server.domain.aggregate import ServerStatus
from app.modules.server.domain.value_objects import default_provider_for_platform
from app.modules.server.infrastructure.providers.base import ServerRuntimeStatus
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_api_key,
    seed_membership,
    seed_server,
    seed_system_state,
    seed_user,
)

SERVER_ID = "srv-iso-target"
OTHER_SERVER_ID = "srv-iso-other"


@pytest.fixture(autouse=True)
def _no_playit_supervisor_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        exposure_commands, "_stop_playit_supervisor_if_idle", AsyncMock(return_value=None)
    )
    # Hermetic live-branches probe: tests stubbing _snapshot must never shell
    # out to a real docker CLI. The real _branches_stopped logic is exercised
    # separately via fake runners in TestBranchesStoppedProbe.
    monkeypatch.setattr(
        isolation_mod,
        "_default_reconcile_docker_runner",
        AsyncMock(return_value=(0, "")),
    )


# ---------------------------------------------------------------------------
# Handler-level role gate (second gate behind require_admin_or_owner)
# ---------------------------------------------------------------------------


class TestRequireIsolationRole:
    @pytest.mark.parametrize(
        "user",
        [
            {"roles": ["owner"]},
            {"roles": ["Owner"]},
            {"roles": ["admin"]},
            {"roles": ["ADMIN"]},
            {"permissions": ["global:*"]},
            {"db_resolved": True, "is_owner_db": True, "global_role": "viewer", "roles": []},
            {"db_resolved": True, "is_owner_db": False, "global_role": "admin"},
            {"db_resolved": True, "is_owner_db": False, "global_role": "Admin"},
        ],
    )
    def test_owner_and_admin_contexts_pass(self, user: dict[str, Any]) -> None:
        _require_isolation_role(user)  # must not raise

    @pytest.mark.parametrize(
        "user",
        [
            {},
            {"roles": []},
            {"roles": ["viewer"]},
            {"roles": ["member"]},
            {"roles": ["server_admin"]},
            {"roles": ["server_admin", "viewer"]},
            # Permission strings alone are not roles for this handler gate;
            # the route dependency admits admin:full contexts before this.
            {"permissions": ["admin:full"]},
            {"permissions": ["server:read"]},
            # db_resolved replaces stale token roles with the live role.
            {
                "db_resolved": True, "is_owner_db": False,
                "global_role": "viewer", "roles": ["admin"],
            },
            {"db_resolved": True, "is_owner_db": False, "global_role": "server_admin"},
            {"db_resolved": True, "is_owner_db": False, "global_role": "member"},
        ],
    )
    def test_other_contexts_are_denied(self, user: dict[str, Any]) -> None:
        with pytest.raises(PermissionDenied, match="owner or administrator"):
            _require_isolation_role(user)


# ---------------------------------------------------------------------------
# HTTP endpoints: dependency + handler gates, downstream passthrough
# ---------------------------------------------------------------------------


class TestIsolationEndpointsHttp:
    @pytest.mark.asyncio
    async def test_owner_admin_only_and_downstream_passthrough(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.routers.versioning import get_branch_runtime_service

        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user("u-iso-owner", "isoowner", role="owner")
        await seed_user("u-iso-admin", "isoadmin", role="admin")
        await seed_user("u-iso-viewer", "isoviewer", role="viewer")
        await seed_user("u-iso-sadmin", "isosadmin", role="server_admin")
        await seed_server(
            SERVER_ID, "Iso Target", tmp_path / SERVER_ID, port=25565, owner_id="u-iso-owner"
        )
        await seed_membership("mem-iso-viewer", SERVER_ID, "u-iso-viewer", "viewer")
        await seed_membership("mem-iso-sadmin", SERVER_ID, "u-iso-sadmin", "server_admin")

        owner_key = await seed_api_key("u-iso-owner", ["admin:full", "global:*"])
        admin_key = await seed_api_key("u-iso-admin", ["admin:full"])
        viewer_key = await seed_api_key("u-iso-viewer", ["server:read"])
        sadmin_key = await seed_api_key(
            "u-iso-sadmin", [f"server.{SERVER_ID}.power", "server:write"]
        )
        # Restricted keys issued to privileged accounts are downgraded by the
        # live-role resolution; escalation keys on weak accounts are filtered.
        owner_restricted_key = await seed_api_key("u-iso-owner", ["server:read"])
        admin_restricted_key = await seed_api_key("u-iso-admin", ["server:read"])
        viewer_escalation_key = await seed_api_key("u-iso-viewer", ["admin:full"])

        app, command_bus, _query_bus, event_bus = build_test_app()
        fake_branches = SimpleNamespace(name="fake-branch-runtime-service")
        app.dependency_overrides[get_branch_runtime_service] = lambda: fake_branches

        status_mock = AsyncMock(return_value=True)
        isolate_mock = AsyncMock(return_value=None)
        monkeypatch.setattr(isolation_mod, "isolation_status", status_mock)
        monkeypatch.setattr(isolation_mod, "isolate_server", isolate_mock)

        denied_headers = {
            "viewer": viewer_key,
            "server_admin-power": sadmin_key,
            "owner-restricted-key": owner_restricted_key,
            "admin-restricted-key": admin_restricted_key,
            "viewer-adminfull-key": viewer_escalation_key,
        }

        async with open_test_client(app) as client:
            # Unauthenticated: 401 on both verbs, downstream never reached.
            assert (await client.get(f"/api/v1/servers/{SERVER_ID}/isolation")).status_code == 401
            assert (await client.post(f"/api/v1/servers/{SERVER_ID}/isolation")).status_code == 401
            status_mock.assert_not_awaited()
            isolate_mock.assert_not_awaited()

            # Authenticated but not owner/admin: 403 on both verbs.
            for label, headers in denied_headers.items():
                res_get = await client.get(
                    f"/api/v1/servers/{SERVER_ID}/isolation", headers=headers
                )
                assert res_get.status_code == 403, (label, "GET", res_get.text)
                res_post = await client.post(
                    f"/api/v1/servers/{SERVER_ID}/isolation", headers=headers
                )
                assert res_post.status_code == 403, (label, "POST", res_post.text)
            status_mock.assert_not_awaited()
            isolate_mock.assert_not_awaited()

            # Owner GET passthrough.
            res = await client.get(f"/api/v1/servers/{SERVER_ID}/isolation", headers=owner_key)
            assert res.status_code == 200, res.text
            assert res.json() == {"isolated": True}
            status_mock.assert_awaited_once_with(SERVER_ID)

            # Admin GET passthrough (False is data, not an error).
            status_mock.return_value = False
            res = await client.get(f"/api/v1/servers/{SERVER_ID}/isolation", headers=admin_key)
            assert res.status_code == 200, res.text
            assert res.json() == {"isolated": False}

            # Owner POST forwards actor, buses, and branch runtime service.
            res = await client.post(f"/api/v1/servers/{SERVER_ID}/isolation", headers=owner_key)
            assert res.status_code == 200, res.text
            assert res.json() == {"isolated": True}
            isolate_mock.assert_awaited_once()
            args = isolate_mock.call_args.args
            assert args[0] == SERVER_ID
            assert args[1] == "u-iso-owner"
            assert args[2] is command_bus
            assert args[3] is event_bus
            assert args[4] is fake_branches

            # Admin POST forwards the admin actor.
            isolate_mock.reset_mock()
            res = await client.post(f"/api/v1/servers/{SERVER_ID}/isolation", headers=admin_key)
            assert res.status_code == 200, res.text
            assert isolate_mock.call_args.args[1] == "u-iso-admin"

            # Unconfirmed isolation surfaces as 409 CONFLICT.
            isolate_mock.side_effect = ConflictError(
                "Isolation unconfirmed. Check runtime and managed routes, then retry."
            )
            res = await client.post(f"/api/v1/servers/{SERVER_ID}/isolation", headers=owner_key)
            assert res.status_code == 409, res.text
            assert res.json()["error_code"] == "CONFLICT"
            assert "Isolation unconfirmed" in res.text


# ---------------------------------------------------------------------------
# isolate_server: audit requested -> success/failed, gather semantics
# ---------------------------------------------------------------------------


async def _audit_rows(server_id: str) -> list[AuditLogModel]:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        rows = (
            await session.execute(
                select(AuditLogModel)
                .where(
                    AuditLogModel.action == "security.server.isolate",
                    AuditLogModel.resource_id == server_id,
                )
                .order_by(AuditLogModel.id.asc())
            )
        ).scalars().all()
        return list(rows)


def _patch_isolate_collaborators(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stopped: Any = True,
    detached: Any = True,
    final_routes: bool = True,
    final_stopped: bool = True,
) -> tuple[AsyncMock, AsyncMock, AsyncMock, AsyncMock]:
    stop_mock = (
        AsyncMock(side_effect=stopped)
        if isinstance(stopped, BaseException)
        else AsyncMock(return_value=stopped)
    )
    routes_mock = (
        AsyncMock(side_effect=detached)
        if isinstance(detached, BaseException)
        else AsyncMock(return_value=detached)
    )
    routes_detached_mock = AsyncMock(return_value=final_routes)
    stopped_mock = AsyncMock(return_value=final_stopped)
    monkeypatch.setattr(
        isolation_mod,
        "_snapshot",
        AsyncMock(return_value=(SimpleNamespace(status=ServerStatus.RUNNING), [])),
    )
    monkeypatch.setattr(isolation_mod, "_stop_runtimes", stop_mock)
    monkeypatch.setattr(isolation_mod, "isolate_server_routes", routes_mock)
    monkeypatch.setattr(isolation_mod, "routes_detached", routes_detached_mock)
    monkeypatch.setattr(isolation_mod, "_stopped", stopped_mock)
    return stop_mock, routes_mock, routes_detached_mock, stopped_mock


class TestIsolateServerAudit:
    @pytest.mark.asyncio
    async def test_success_audits_requested_then_success(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stop_mock, routes_mock, routes_detached_mock, stopped_mock = _patch_isolate_collaborators(
            monkeypatch
        )
        bus = SimpleNamespace(name="bus")
        branches = SimpleNamespace(name="branches")
        events = SimpleNamespace(name="events")

        await isolation_mod.isolate_server(SERVER_ID, "u-actor-1", bus, events, branches)  # type: ignore[arg-type]

        stop_mock.assert_awaited_once_with(SERVER_ID, bus, branches)
        routes_mock.assert_awaited_once_with(SERVER_ID, events)
        routes_detached_mock.assert_awaited_once_with(SERVER_ID)
        stopped_mock.assert_awaited_once_with(SERVER_ID)

        rows = await _audit_rows(SERVER_ID)
        assert [(r.actor_type, r.actor_id, r.resource_type, r.outcome) for r in rows] == [
            ("user", "u-actor-1", "server", "requested"),
            ("user", "u-actor-1", "server", "success"),
        ]
        assert database._session_factory is not None
        async with database._session_factory() as session:
            chain = await AuditLogger(session).verify_chain()
        assert chain["valid"] is True, chain

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("kwargs", "expect_final_routes_call", "expect_final_stopped_call"),
        [
            ({"detached": False}, False, False),
            ({"stopped": False}, False, False),
            ({"stopped": RuntimeError("stop boom")}, False, False),
            ({"detached": RuntimeError("routes boom")}, False, False),
            ({"final_routes": False}, True, False),
            ({"final_stopped": False}, True, True),
        ],
        ids=[
            "routes-unconfirmed",
            "stop-unconfirmed",
            "stop-raises",
            "routes-raises",
            "final-routes-unconfirmed",
            "final-runtime-unconfirmed",
        ],
    )
    async def test_failures_audit_requested_then_failed_and_attempt_both(
        self,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict[str, Any],
        expect_final_routes_call: bool,
        expect_final_stopped_call: bool,
    ) -> None:
        stop_mock, routes_mock, routes_detached_mock, stopped_mock = _patch_isolate_collaborators(
            monkeypatch, **kwargs
        )

        with pytest.raises(ConflictError, match="Isolation unconfirmed"):
            await isolation_mod.isolate_server(
                SERVER_ID, "u-actor-2", SimpleNamespace(), None, SimpleNamespace()  # type: ignore[arg-type]
            )

        # Both arms are attempted even when the other one fails (gather).
        stop_mock.assert_awaited_once()
        routes_mock.assert_awaited_once()
        assert (routes_detached_mock.await_count == 1) is expect_final_routes_call
        assert (stopped_mock.await_count == 1) is expect_final_stopped_call

        rows = await _audit_rows(SERVER_ID)
        assert [(r.actor_id, r.outcome) for r in rows] == [
            ("u-actor-2", "requested"),
            ("u-actor-2", "failed"),
        ]

    @pytest.mark.asyncio
    async def test_snapshot_failure_propagates_before_any_audit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            isolation_mod, "_snapshot", AsyncMock(side_effect=NotFoundError("no such server"))
        )

        with pytest.raises(NotFoundError):
            await isolation_mod.isolate_server(
                SERVER_ID, "u-actor-3", SimpleNamespace(), None, SimpleNamespace()  # type: ignore[arg-type]
            )

        # The existence snapshot runs before the "requested" audit row.
        assert await _audit_rows(SERVER_ID) == []


# ---------------------------------------------------------------------------
# _stop_runtimes: force stop main, emergency-stop branches, verify exit
# ---------------------------------------------------------------------------


class _FakeLeaseManager:
    def __init__(self, *, assert_error: Exception | None = None) -> None:
        self.token = object()
        self.acquired: list[tuple[str, Any]] = []
        self.asserted: list[Any] = []
        self._assert_error = assert_error

    @asynccontextmanager
    async def acquire(self, server_id: str, holder: Any = None):  # type: ignore[no-untyped-def]
        self.acquired.append((server_id, holder))
        yield self.token

    async def assert_current(self, token: Any) -> None:
        if self._assert_error is not None:
            raise self._assert_error
        self.asserted.append(token)


class _FakeBus:
    def __init__(self, result: CommandResult) -> None:
        self._result = result
        self.sent: list[Any] = []

    async def send(self, command: Any) -> CommandResult:
        self.sent.append(command)
        return self._result


def _fake_server(status: ServerStatus, *, deployed: bool = True) -> SimpleNamespace:
    deployment = (
        SimpleNamespace(server_directory=lambda: "/srv/root") if deployed else None
    )
    return SimpleNamespace(status=status, deployment=deployment)


class TestStopRuntimes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status", [ServerStatus.STARTING, ServerStatus.RUNNING, ServerStatus.STOPPING]
    )
    async def test_active_main_server_gets_force_stop(
        self, monkeypatch: pytest.MonkeyPatch, status: ServerStatus
    ) -> None:
        manager = _FakeLeaseManager()
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        runtimes = [
            SimpleNamespace(id="rt-1", branch_name="dev"),
            SimpleNamespace(id="rt-2", branch_name="feature-x"),
        ]
        monkeypatch.setattr(
            isolation_mod, "_snapshot", AsyncMock(return_value=(_fake_server(status), runtimes))
        )
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=True))
        bus = _FakeBus(CommandResult(success=True, data={"stop_confirmed": True}))
        branches = AsyncMock()

        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, branches)  # type: ignore[arg-type]

        assert result is True
        assert manager.acquired == [(SERVER_ID, "isolate")]
        assert manager.asserted == [manager.token]
        assert len(bus.sent) == 1
        command = bus.sent[0]
        assert isinstance(command, StopServerCommand)
        assert command.server_id == SERVER_ID
        assert command.force is True
        assert command.reason == "Emergency network isolation"
        assert branches.stop_branch_runtime.await_count == 2
        first, second = branches.stop_branch_runtime.await_args_list
        assert first.args == (SERVER_ID, "/srv/root", "dev")
        assert first.kwargs == {"runtime_id": "rt-1", "emergency": True}
        assert second.args == (SERVER_ID, "/srv/root", "feature-x")
        assert second.kwargs == {"runtime_id": "rt-2", "emergency": True}

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status",
        [
            ServerStatus.CREATED,
            ServerStatus.STOPPED,
            ServerStatus.CRASHED,
            ServerStatus.PROVISIONING,
        ],
    )
    async def test_inactive_main_server_is_not_sent_stop(
        self, monkeypatch: pytest.MonkeyPatch, status: ServerStatus
    ) -> None:
        manager = _FakeLeaseManager()
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        monkeypatch.setattr(
            isolation_mod, "_snapshot", AsyncMock(return_value=(_fake_server(status), []))
        )
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=True))
        bus = _FakeBus(CommandResult(success=True, data={"stop_confirmed": True}))
        branches = AsyncMock()

        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, branches)  # type: ignore[arg-type]

        assert result is True
        assert bus.sent == []
        branches.stop_branch_runtime.assert_not_awaited()
        assert manager.asserted == [manager.token]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("bus_result", "expected"),
        [
            (CommandResult(success=True, data={"stop_confirmed": True}), True),
            (CommandResult(success=False, data={"stop_confirmed": True}), False),
            (CommandResult(success=True, data={"stop_confirmed": False}), False),
            (CommandResult(success=True, data={}), False),
            (CommandResult(success=True, data=None), False),
        ],
    )
    async def test_main_stop_requires_confirmed_result(
        self,
        monkeypatch: pytest.MonkeyPatch,
        bus_result: CommandResult,
        expected: bool,
    ) -> None:
        manager = _FakeLeaseManager()
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _fake_server(ServerStatus.RUNNING),
                    [SimpleNamespace(id="rt-1", branch_name="dev")],
                )
            ),
        )
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=True))
        branches = AsyncMock()

        result = await isolation_mod._stop_runtimes(SERVER_ID, _FakeBus(bus_result), branches)  # type: ignore[arg-type]

        assert result is expected
        # Branch emergency stops are still attempted when the main stop fails.
        branches.stop_branch_runtime.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_branch_without_name_or_deployment_is_unconfirmed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = _FakeLeaseManager()
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=True))
        bus = _FakeBus(CommandResult(success=True, data={"stop_confirmed": True}))
        branches = AsyncMock()

        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _fake_server(ServerStatus.STOPPED),
                    [
                        SimpleNamespace(id="rt-blank", branch_name=""),
                        SimpleNamespace(id="rt-none", branch_name=None),
                        SimpleNamespace(id="rt-ok", branch_name="dev"),
                    ],
                )
            ),
        )
        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, branches)  # type: ignore[arg-type]
        assert result is False
        branches.stop_branch_runtime.assert_awaited_once()
        assert branches.stop_branch_runtime.call_args.args[2] == "dev"

        branches.reset_mock()
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _fake_server(ServerStatus.STOPPED, deployed=False),
                    [SimpleNamespace(id="rt-ok", branch_name="dev")],
                )
            ),
        )
        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, branches)  # type: ignore[arg-type]
        assert result is False
        branches.stop_branch_runtime.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_branch_failure_continues_and_final_verify_gates(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        manager = _FakeLeaseManager()
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _fake_server(ServerStatus.RUNNING),
                    [
                        SimpleNamespace(id="rt-1", branch_name="dev"),
                        SimpleNamespace(id="rt-2", branch_name="feature-x"),
                    ],
                )
            ),
        )
        bus = _FakeBus(CommandResult(success=True, data={"stop_confirmed": True}))

        stopped_mock = AsyncMock(return_value=True)
        monkeypatch.setattr(isolation_mod, "_stopped", stopped_mock)
        branches = AsyncMock()
        branches.stop_branch_runtime.side_effect = [RuntimeError("docker boom"), None]
        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, branches)  # type: ignore[arg-type]
        assert result is False
        assert branches.stop_branch_runtime.await_count == 2

        # Even with every stop confirmed, a failing runtime re-verification
        # keeps the result unconfirmed.
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=False))
        result = await isolation_mod._stop_runtimes(SERVER_ID, bus, AsyncMock())  # type: ignore[arg-type]
        assert result is False

    @pytest.mark.asyncio
    async def test_lease_loss_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        manager = _FakeLeaseManager(assert_error=RuntimeError("lease lost"))
        monkeypatch.setattr(isolation_mod, "get_lifecycle_lease_manager", lambda: manager)
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(return_value=(_fake_server(ServerStatus.STOPPED), [])),
        )
        monkeypatch.setattr(isolation_mod, "_stopped", AsyncMock(return_value=True))

        with pytest.raises(RuntimeError, match="lease lost"):
            await isolation_mod._stop_runtimes(
                SERVER_ID, _FakeBus(CommandResult(success=True)), AsyncMock()  # type: ignore[arg-type]
            )


# ---------------------------------------------------------------------------
# _stopped + isolation_status verification
# ---------------------------------------------------------------------------


def _stopped_server(
    status: ServerStatus,
    *,
    external_id: str = "",
    provider: str | None = "docker",
    runtime_present: bool = True,
) -> SimpleNamespace:
    runtime = (
        SimpleNamespace(
            external_id=external_id, provider=provider, port=25565, pid=None, start_time=None
        )
        if runtime_present
        else None
    )
    return SimpleNamespace(
        id="srv-verify",
        name="Verify",
        status=status,
        runtime=runtime,
        deployment=SimpleNamespace(server_directory=lambda: "/srv/root"),
        properties=SimpleNamespace(port=SimpleNamespace(value=25565)),
    )


class _FakeProvider:
    def __init__(self, status: ServerRuntimeStatus) -> None:
        self._status = status
        self.handles: list[Any] = []

    async def status(self, handle: Any) -> ServerRuntimeStatus:
        self.handles.append(handle)
        return self._status


class TestStoppedVerification:
    @pytest.mark.asyncio
    async def test_active_branch_runtimes_or_server_status_mean_not_stopped(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider_gets: list[Any] = []
        fake_provider = _FakeProvider(ServerRuntimeStatus.STOPPED)
        monkeypatch.setattr(
            isolation_mod,
            "provider_factory",
            SimpleNamespace(get=lambda p: provider_gets.append(p) or fake_provider),
        )

        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _stopped_server(ServerStatus.STOPPED),
                    [SimpleNamespace(id="rt-live")],
                )
            ),
        )
        assert await isolation_mod._stopped("srv-verify") is False

        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(return_value=(_stopped_server(ServerStatus.RUNNING), [])),
        )
        assert await isolation_mod._stopped("srv-verify") is False
        assert provider_gets == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "runtime_present", "expected"),
        [
            (ServerStatus.STOPPED, True, True),
            (ServerStatus.CREATED, True, True),
            (ServerStatus.CRASHED, True, False),
            (ServerStatus.STOPPED, False, True),
            (ServerStatus.CRASHED, False, False),
        ],
    )
    async def test_no_handle_status_shortcut(
        self,
        monkeypatch: pytest.MonkeyPatch,
        status: ServerStatus,
        runtime_present: bool,
        expected: bool,
    ) -> None:
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _stopped_server(status, runtime_present=runtime_present),
                    [],
                )
            ),
        )
        assert await isolation_mod._stopped("srv-verify") is expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider_status", "expected"),
        [
            (ServerRuntimeStatus.STOPPED, True),
            (ServerRuntimeStatus.EXITED_ERROR, True),
            (ServerRuntimeStatus.RUNNING, False),
            (ServerRuntimeStatus.UNKNOWN, False),
        ],
    )
    async def test_provider_status_is_the_runtime_proof(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider_status: ServerRuntimeStatus,
        expected: bool,
    ) -> None:
        gets: list[Any] = []
        fake_provider = _FakeProvider(provider_status)
        monkeypatch.setattr(
            isolation_mod,
            "provider_factory",
            SimpleNamespace(get=lambda p: gets.append(p) or fake_provider),
        )
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _stopped_server(ServerStatus.STOPPED, external_id="ctr-1"),
                    [],
                )
            ),
        )

        assert await isolation_mod._stopped("srv-verify") is expected
        assert gets == ["docker"]
        assert fake_provider.handles[0].server_id == "srv-verify"
        assert fake_provider.handles[0].external_id == "ctr-1"

    @pytest.mark.asyncio
    async def test_missing_provider_uses_platform_default(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gets: list[Any] = []
        fake_provider = _FakeProvider(ServerRuntimeStatus.STOPPED)
        monkeypatch.setattr(
            isolation_mod,
            "provider_factory",
            SimpleNamespace(get=lambda p: gets.append(p) or fake_provider),
        )
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _stopped_server(
                        ServerStatus.STOPPED, external_id="ctr-1", provider=None
                    ),
                    [],
                )
            ),
        )

        assert await isolation_mod._stopped("srv-verify") is True
        assert gets == [default_provider_for_platform()]


class TestIsolationStatus:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("outcomes", "routes", "stopped", "expected"),
        [
            ([], True, True, False),
            (["requested"], True, True, False),
            (["failed"], True, True, False),
            (["success"], True, True, True),
            (["success"], False, True, False),
            (["success"], True, False, False),
            (["success", "failed"], True, True, False),
            (["failed", "success"], True, True, True),
        ],
    )
    async def test_latest_audit_outcome_gates_status(
        self,
        monkeypatch: pytest.MonkeyPatch,
        outcomes: list[str],
        routes: bool,
        stopped: bool,
        expected: bool,
    ) -> None:
        for outcome in outcomes:
            await isolation_mod._audit(SERVER_ID, "u-actor-status", outcome)
        routes_mock = AsyncMock(return_value=routes)
        stopped_mock = AsyncMock(return_value=stopped)
        monkeypatch.setattr(isolation_mod, "routes_detached", routes_mock)
        monkeypatch.setattr(isolation_mod, "_stopped", stopped_mock)

        assert await isolation_mod.isolation_status(SERVER_ID) is expected
        if not outcomes or outcomes[-1] != "success":
            routes_mock.assert_not_awaited()
            stopped_mock.assert_not_awaited()


# ---------------------------------------------------------------------------
# Route teardown: all branches of one server only, pending + retry
# ---------------------------------------------------------------------------


async def _seed_server_row(tmp_path: Path, server_id: str) -> None:
    await seed_server(server_id, server_id, tmp_path / server_id, port=25565)


async def _get_exposure(server_id: str, branch: str = "main") -> ServerExposure:
    async with UnitOfWork() as uow:
        exp = await SQLServerExposureRepository(uow.session).get(server_id, branch_name=branch)
    assert exp is not None
    return exp


class TestIsolateServerRoutes:
    @pytest.mark.asyncio
    async def test_all_branches_of_one_server_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        await _seed_server_row(tmp_path, OTHER_SERVER_ID)
        for server_id, branch, tunnel in [
            (SERVER_ID, "main", "tun-main"),
            (SERVER_ID, "dev", "tun-dev"),
            (OTHER_SERVER_ID, "main", "tun-other"),
        ]:
            exposure_id = f"exp-{server_id}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=server_id,
                        method=ExposureMethod.PLAYIT,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=DesiredState.ENABLED,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{server_id}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.ACTIVE,
                                public_address="mc.example.com:25565",
                                playit_tunnel_id=tunnel,
                            )
                        ],
                    )
                )
                await uow.commit()

        deleted_tunnels: list[Any] = []

        async def _fake_delete(_agent: Any, **kwargs: Any) -> bool:
            deleted_tunnels.append(kwargs.get("tunnel_id"))
            return True

        monkeypatch.setattr(exposure_commands, "_delete_owned_playit_route", _fake_delete)

        assert await isolate_server_routes(SERVER_ID, None) is True
        assert set(deleted_tunnels) == {"tun-main", "tun-dev"}

        for branch in ("main", "dev"):
            exp = await _get_exposure(SERVER_ID, branch)
            assert exp.desired_state == DesiredState.DISABLED
            assert exp.targets[0].status == ExposureStatus.DISABLED
            assert exp.targets[0].error_code is None
            assert exp.targets[0].playit_tunnel_id is None
            assert exp.targets[0].public_address is None
        assert await routes_detached(SERVER_ID) is True

        other = await _get_exposure(OTHER_SERVER_ID, "main")
        assert other.desired_state == DesiredState.ENABLED
        assert other.targets[0].status == ExposureStatus.ACTIVE
        assert other.targets[0].playit_tunnel_id == "tun-other"

    @pytest.mark.asyncio
    async def test_pending_failure_continues_then_retry_clears_only_pending(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        for branch, desired, pending, tunnel in [
            ("main", DesiredState.DISABLED, True, "tun-main"),
            ("dev", DesiredState.ENABLED, False, "tun-dev"),
        ]:
            exposure_id = f"exp-{SERVER_ID}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=SERVER_ID,
                        method=ExposureMethod.PLAYIT,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=desired,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{SERVER_ID}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.ACTIVE,
                                public_address="mc.example.com:25565",
                                playit_tunnel_id=tunnel,
                                error_code=TEARDOWN_PENDING if pending else None,
                                error_message="Managed route removal is not yet confirmed."
                                if pending
                                else None,
                            )
                        ],
                    )
                )
                await uow.commit()

        calls: list[Any] = []

        async def _flaky_delete(_agent: Any, **kwargs: Any) -> bool:
            calls.append(kwargs.get("tunnel_id"))
            return kwargs.get("tunnel_id") != "tun-main"

        monkeypatch.setattr(exposure_commands, "_delete_owned_playit_route", _flaky_delete)

        assert await isolate_server_routes(SERVER_ID, None) is False
        main = await _get_exposure(SERVER_ID, "main")
        assert main.desired_state == DesiredState.DISABLED
        assert main.targets[0].error_code == TEARDOWN_PENDING
        assert main.targets[0].status == ExposureStatus.ACTIVE
        assert main.targets[0].playit_tunnel_id == "tun-main"
        dev = await _get_exposure(SERVER_ID, "dev")
        assert dev.desired_state == DesiredState.DISABLED
        assert dev.targets[0].status == ExposureStatus.DISABLED
        assert dev.targets[0].error_code is None
        assert await routes_detached(SERVER_ID) is False

        calls.clear()

        async def _ok_delete(_agent: Any, **kwargs: Any) -> bool:
            calls.append(kwargs.get("tunnel_id"))
            return True

        monkeypatch.setattr(exposure_commands, "_delete_owned_playit_route", _ok_delete)
        assert await isolate_server_routes(SERVER_ID, None) is True
        # Retry touches only the still-pending main target.
        assert calls == ["tun-main"]
        main = await _get_exposure(SERVER_ID, "main")
        assert main.targets[0].status == ExposureStatus.DISABLED
        assert main.targets[0].error_code is None
        assert main.targets[0].playit_tunnel_id is None
        assert await routes_detached(SERVER_ID) is True

    @pytest.mark.asyncio
    async def test_branch_exception_does_not_stop_sibling_branches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        for branch, tunnel in [("main", "tun-main"), ("dev", "tun-dev")]:
            exposure_id = f"exp-{SERVER_ID}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=SERVER_ID,
                        method=ExposureMethod.PLAYIT,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=DesiredState.ENABLED,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{SERVER_ID}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.ACTIVE,
                                public_address="mc.example.com:25565",
                                playit_tunnel_id=tunnel,
                            )
                        ],
                    )
                )
                await uow.commit()

        real_disable = exposure_commands._disable_server_route

        async def _flaky_disable(
            server_id: str, branch_name: str, *, event_bus: Any
        ) -> Any:
            if branch_name == "main":
                raise RuntimeError("disable boom")
            return await real_disable(server_id, branch_name, event_bus=event_bus)

        monkeypatch.setattr(exposure_commands, "_disable_server_route", _flaky_disable)
        monkeypatch.setattr(
            exposure_commands, "_delete_owned_playit_route", AsyncMock(return_value=True)
        )

        assert await isolate_server_routes(SERVER_ID, None) is False
        dev = await _get_exposure(SERVER_ID, "dev")
        assert dev.desired_state == DesiredState.DISABLED
        assert dev.targets[0].error_code is None
        main = await _get_exposure(SERVER_ID, "main")
        assert main.desired_state == DesiredState.ENABLED
        assert main.targets[0].status == ExposureStatus.ACTIVE
        assert await routes_detached(SERVER_ID) is False

    @pytest.mark.asyncio
    async def test_no_exposures_is_detached(self, tmp_path: Path) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        assert await isolate_server_routes(SERVER_ID, None) is True
        assert await routes_detached(SERVER_ID) is True

    @pytest.mark.asyncio
    async def test_port_forward_pending_retry_and_manual_host_shortcut(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        specs = [
            # branch, subdomain_prefix, base_domain, public_address
            ("pf", None, None, "198.51.100.4:25566"),
            ("manualpf", "", "mc.example.com", "mc.example.com:25567"),
        ]
        for branch, prefix, domain, public in specs:
            exposure_id = f"exp-{SERVER_ID}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=SERVER_ID,
                        method=ExposureMethod.PORT_FORWARD,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=DesiredState.ENABLED,
                        subdomain_prefix=prefix,
                        base_domain=domain,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{SERVER_ID}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.ACTIVE,
                                public_address=public,
                            )
                        ],
                    )
                )
                await uow.commit()

        delete_calls: list[tuple[Any, Any]] = []
        confirmed = {"value": False}

        async def _fake_delete_mapping(
            _self: Any, external_port: int, protocol: str = "TCP", **_kwargs: Any
        ) -> bool:
            delete_calls.append((external_port, protocol))
            return confirmed["value"]

        monkeypatch.setattr(AsyncUPnPService, "delete_mapping", _fake_delete_mapping)

        # Unconfirmed UPnP removal: pf stays pending; the manual-host branch
        # needs no provider call and clears immediately.
        assert await isolate_server_routes(SERVER_ID, None) is False
        assert delete_calls == [(25566, "TCP")]
        pf = await _get_exposure(SERVER_ID, "pf")
        assert pf.desired_state == DesiredState.DISABLED
        assert pf.targets[0].error_code == TEARDOWN_PENDING
        manual = await _get_exposure(SERVER_ID, "manualpf")
        assert manual.desired_state == DesiredState.DISABLED
        assert manual.targets[0].status == ExposureStatus.DISABLED
        assert manual.targets[0].error_code is None

        confirmed["value"] = True
        delete_calls.clear()
        assert await isolate_server_routes(SERVER_ID, None) is True
        assert delete_calls == [(25566, "TCP")]
        assert await routes_detached(SERVER_ID) is True


class TestBranchTeardownDefer:
    @pytest.mark.asyncio
    async def test_branch_teardown_defers_and_preserves_desired_enabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        for branch, tunnel in [("main", "tun-main"), ("dev", "tun-dev")]:
            exposure_id = f"exp-{SERVER_ID}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=SERVER_ID,
                        method=ExposureMethod.PLAYIT,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=DesiredState.ENABLED,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{SERVER_ID}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.ACTIVE,
                                public_address="mc.example.com:25565",
                                playit_tunnel_id=tunnel,
                            )
                        ],
                    )
                )
                await uow.commit()

        deleted: list[Any] = []

        async def _fake_delete(_agent: Any, **kwargs: Any) -> bool:
            deleted.append(kwargs.get("tunnel_id"))
            return True

        monkeypatch.setattr(exposure_commands, "_delete_owned_playit_route", _fake_delete)

        await exposure_commands.teardown_branch_exposure(SERVER_ID, "main")
        assert deleted == []

        await exposure_commands.teardown_branch_exposure(SERVER_ID, "dev")

        assert deleted == ["tun-dev"]
        dev = await _get_exposure(SERVER_ID, "dev")
        assert dev.desired_state == DesiredState.ENABLED
        assert dev.targets[0].status == ExposureStatus.PENDING_START
        assert dev.targets[0].error_code == "PENDING_START"
        assert dev.targets[0].public_address is None
        assert dev.targets[0].playit_tunnel_id is None

        main = await _get_exposure(SERVER_ID, "main")
        assert main.desired_state == DesiredState.ENABLED
        assert main.targets[0].status == ExposureStatus.ACTIVE
        assert main.targets[0].public_address == "mc.example.com:25565"
        assert main.targets[0].playit_tunnel_id == "tun-main"


class TestRoutesDetachedCloudflare:
    @pytest.mark.asyncio
    async def test_running_supervisor_blocks_detached_per_branch_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        for branch in ("main", "dev"):
            exposure_id = f"exp-{SERVER_ID}-{branch}"
            async with UnitOfWork() as uow:
                await SQLServerExposureRepository(uow.session).save(
                    ServerExposure(
                        server_id=SERVER_ID,
                        method=ExposureMethod.CLOUDFLARE_TCP,
                        id=exposure_id,
                        branch_name=branch,
                        desired_state=DesiredState.DISABLED,
                        targets=[
                            ServerExposureTarget(
                                id=f"tgt-{SERVER_ID}-{branch}",
                                exposure_id=exposure_id,
                                local_port=25565,
                                protocol=TargetProtocol.TCP,
                                service_type=ServiceType.JAVA,
                                status=ExposureStatus.DISABLED,
                                public_address="mc.example.com:25565",
                            )
                        ],
                    )
                )
                await uow.commit()

        running = {SERVER_ID: False, f"{SERVER_ID}:dev": False}
        keys_seen: list[str] = []

        def _fake_supervisor(key: str) -> SimpleNamespace:
            keys_seen.append(key)
            return SimpleNamespace(is_running=running[key])

        monkeypatch.setattr(
            exposure_commands, "get_server_cloudflared_supervisor", _fake_supervisor
        )

        assert await routes_detached(SERVER_ID) is True
        assert set(keys_seen) == {SERVER_ID, f"{SERVER_ID}:dev"}

        keys_seen.clear()
        running[f"{SERVER_ID}:dev"] = True
        assert await routes_detached(SERVER_ID) is False
        assert f"{SERVER_ID}:dev" in keys_seen

        keys_seen.clear()
        running[f"{SERVER_ID}:dev"] = False
        running[SERVER_ID] = True
        assert await routes_detached(SERVER_ID) is False
        assert SERVER_ID in keys_seen

    @pytest.mark.asyncio
    async def test_pending_target_blocks_detached_even_when_desired_disabled(
        self, tmp_path: Path
    ) -> None:
        await _seed_server_row(tmp_path, SERVER_ID)
        exposure_id = f"exp-{SERVER_ID}-main"
        async with UnitOfWork() as uow:
            await SQLServerExposureRepository(uow.session).save(
                ServerExposure(
                    server_id=SERVER_ID,
                    method=ExposureMethod.PLAYIT,
                    id=exposure_id,
                    branch_name="main",
                    desired_state=DesiredState.DISABLED,
                    targets=[
                        ServerExposureTarget(
                            id=f"tgt-{SERVER_ID}-main",
                            exposure_id=exposure_id,
                            local_port=25565,
                            protocol=TargetProtocol.TCP,
                            service_type=ServiceType.JAVA,
                            status=ExposureStatus.ACTIVE,
                            public_address="mc.example.com:25565",
                            playit_tunnel_id="tun-main",
                            error_code=TEARDOWN_PENDING,
                            error_message="Managed route removal is not yet confirmed.",
                        )
                    ],
                )
            )
            await uow.commit()

        assert await routes_detached(SERVER_ID) is False


class TestBranchesStoppedProbe:
    """Real _branches_stopped logic via a fake docker runner (no CLI)."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("runner_result", "expected"),
        [
            ((0, ""), True),
            ((0, "  \n"), True),
            ((0, "abc123container\n"), False),
            ((1, ""), False),
        ],
        ids=["empty-ok", "blank-ok", "live-container", "inspect-rc"],
    )
    async def test_branches_stopped_interprets_runner_output(
        self,
        monkeypatch: pytest.MonkeyPatch,
        runner_result: tuple[int, str],
        expected: bool,
    ) -> None:
        seen: list[list[str]] = []

        async def _runner(args: list[str]) -> tuple[int, str]:
            seen.append(list(args))
            return runner_result

        monkeypatch.setattr(isolation_mod, "_default_reconcile_docker_runner", _runner)
        assert await isolation_mod._branches_stopped("srv-verify") is expected
        assert seen == [[
            "ps", "--quiet", "--filter", "label=com.onx-manager.role=branch-runtime",
            "--filter", "label=com.onx-manager.server_id=srv-verify",
        ]]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "exc", [OSError("no docker"), TimeoutError("timed out")], ids=["oserror", "timeout"]
    )
    async def test_branches_stopped_runner_failures_fail_closed(
        self, monkeypatch: pytest.MonkeyPatch, exc: BaseException
    ) -> None:
        async def _runner(_args: list[str]) -> tuple[int, str]:
            raise exc

        monkeypatch.setattr(isolation_mod, "_default_reconcile_docker_runner", _runner)
        assert await isolation_mod._branches_stopped("srv-verify") is False

    @pytest.mark.asyncio
    async def test_stopped_rejected_when_live_docker_branch_exists_despite_rows(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        gets: list[Any] = []
        fake_provider = _FakeProvider(ServerRuntimeStatus.STOPPED)
        monkeypatch.setattr(
            isolation_mod,
            "provider_factory",
            SimpleNamespace(get=lambda p: gets.append(p) or fake_provider),
        )
        monkeypatch.setattr(
            isolation_mod,
            "_snapshot",
            AsyncMock(
                return_value=(
                    _stopped_server(ServerStatus.STOPPED, external_id="ctr-1"),
                    [],
                )
            ),
        )

        async def _runner(_args: list[str]) -> tuple[int, str]:
            return (0, "livebranchcontainer\n")

        monkeypatch.setattr(isolation_mod, "_default_reconcile_docker_runner", _runner)
        assert await isolation_mod._stopped("srv-verify") is False
        assert gets == []
