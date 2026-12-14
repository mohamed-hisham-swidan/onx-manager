"""API-key scope guards, legacy-empty denial, and scope-before-lookup probes."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import HTTPException

from app.api.deps import (
    require_alert_rule_permission,
    require_backup_permission,
    require_exposure_grant,
    require_files_read_permission,
    require_operation_permission,
    require_schedule_permission,
    require_server_permission,
    require_versioning_permission,
)
from app.core.exceptions import PermissionDenied
from app.core.persistence.db import database
from app.modules.backup.infrastructure.models import BackupJobModel
from app.modules.monitoring.infrastructure.models import AlertRuleModel
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_membership,
    seed_principal_api_key,
    seed_server,
    seed_user,
)


class _FakeRequest:
    def __init__(
        self,
        *,
        path_params: dict[str, str] | None = None,
        query_params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        method: str = "GET",
    ) -> None:
        self.path_params = path_params or {}
        self.query_params = query_params or {}
        self.headers: dict[str, str] = {}
        self.method = method
        self._body = body or {}

    async def json(self) -> dict[str, Any]:
        return self._body


def _key_user(user_id: str, permissions: list[str]) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "roles": [],
        "permissions": permissions,
        "auth_type": "api_key",
    }


async def _seed_owner_server() -> None:
    await seed_user("u-scope-owner", "scopeowner", role="owner")
    await seed_server("srv-scope", "Scope Server", None, owner_id="u-scope-owner")
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            BackupJobModel(
                id="bk-scope",
                server_id="srv-scope",
                backup_type="full",
                status="completed",
                size_bytes=1,
                checksum="x",
                storage_path="/private/backups/pkg.tar",
            )
        )
        session.add(
            AlertRuleModel(
                id="rule-scope",
                server_id="srv-scope",
                metric_name="tps",
                condition="lt",
                threshold=10.0,
                severity="warning",
                enabled=True,
                cooldown_minutes=15,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_legacy_empty_key_denied_by_server_guard() -> None:
    await _seed_owner_server()
    req = _FakeRequest(path_params={"server_id": "srv-scope"})
    legacy = _key_user("u-scope-owner", [])
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_server_permission("server.{id}.view")
        with pytest.raises(PermissionDenied) as exc:
            await check(request=req, db=session, current_user=legacy)
        assert exc.value.http_status == 403

        read_only = _key_user("u-scope-owner", ["server:read"])
        assert (await check(request=req, db=session, current_user=read_only))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_legacy_empty_key_denied_by_exposure_guard() -> None:
    await _seed_owner_server()
    req = _FakeRequest(path_params={"server_id": "srv-scope"})
    legacy = _key_user("u-scope-owner", [])
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_exposure_grant("server.{id}.exposure.view")
        with pytest.raises(PermissionDenied):
            await check(request=req, db=session, current_user=legacy)

        read_only = {
            **_key_user("u-scope-owner", ["server:read"]),
            "db_resolved": True,
            "global_role": "server_admin",
            "server_memberships": {"srv-scope": "server_admin"},
            "owned_server_ids": [],
            "all_servers_access": False,
            "denied_permissions": [],
        }
        # server:read satisfies the view alias; membership then authorizes.
        assert (await check(request=req, db=session, current_user=read_only))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_legacy_empty_key_denied_by_backup_guard() -> None:
    await _seed_owner_server()
    req = _FakeRequest(path_params={"backup_id": "bk-scope"})
    legacy = _key_user("u-scope-owner", [])
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_backup_permission("backup:read")
        with pytest.raises(PermissionDenied):
            await check(request=req, db=session, current_user=legacy)

        allowed = _key_user("u-scope-owner", ["backup:read"])
        assert (await check(request=req, db=session, current_user=allowed))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_legacy_empty_key_denied_by_files_guard() -> None:
    await _seed_owner_server()
    req = _FakeRequest(path_params={"server_id": "srv-scope"})
    legacy = _key_user("u-scope-owner", [])
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_files_read_permission()
        with pytest.raises(PermissionDenied):
            await check(request=req, db=session, current_user=legacy)

        allowed = _key_user("u-scope-owner", ["server:read"])
        assert (await check(request=req, db=session, current_user=allowed))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_legacy_empty_key_denied_by_versioning_guard() -> None:
    await _seed_owner_server()
    req = _FakeRequest(path_params={"server_id": "srv-scope"})
    legacy = _key_user("u-scope-owner", [])
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_versioning_permission("server:version:read")
        with pytest.raises(PermissionDenied):
            await check(request=req, db=session, current_user=legacy)

        allowed = _key_user("u-scope-owner", ["server:version:read"])
        assert (await check(request=req, db=session, current_user=allowed))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_alert_guard_scope_before_lookup_and_allows_existing_rule() -> None:
    await _seed_owner_server()
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_alert_rule_permission()

        missing_req = _FakeRequest(path_params={"alert_rule_id": "missing-rule"})
        read_only = _key_user("u-scope-owner", ["server:read"])
        with pytest.raises(PermissionDenied) as exc:
            await check(request=missing_req, db=session, current_user=read_only)
        assert "API key lacks" in str(exc.value)

        existing_req = _FakeRequest(path_params={"alert_rule_id": "rule-scope"})
        writer = _key_user("u-scope-owner", ["server:write"])
        assert (await check(request=existing_req, db=session, current_user=writer))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_schedule_guard_scope_before_lookup_for_create_and_delete() -> None:
    await _seed_owner_server()
    assert database._session_factory is not None
    async with database._session_factory() as session:
        check = require_schedule_permission()

        create_req = _FakeRequest(
            method="POST",
            body={"params": {"server_id": "srv-scope"}},
        )
        read_only = _key_user("u-scope-owner", ["server:read"])
        with pytest.raises(PermissionDenied) as exc_create:
            await check(request=create_req, db=session, current_user=read_only)
        assert "API key lacks" in str(exc_create.value)

        delete_req = _FakeRequest(path_params={"schedule_id": "missing-schedule"})
        with pytest.raises(PermissionDenied) as exc_delete:
            await check(request=delete_req, db=session, current_user=read_only)
        assert "API key lacks" in str(exc_delete.value)

        writer = _key_user("u-scope-owner", ["server:write"])
        assert (await check(request=create_req, db=session, current_user=writer))[
            "user_id"
        ] == "u-scope-owner"


@pytest.mark.asyncio
async def test_operation_guard_scope_before_404_for_read_cancel_retry_create() -> None:
    await _seed_owner_server()
    assert database._session_factory is not None
    async with database._session_factory() as session:
        read_key = _key_user("u-scope-owner", ["server:read"])
        write_key = _key_user("u-scope-owner", ["server:write"])
        backup_key = _key_user("u-scope-owner", ["backup:read"])

        missing_op = _FakeRequest(path_params={"operation_id": "missing-op"})
        read_check = require_operation_permission("server:read")
        with pytest.raises(PermissionDenied) as exc_read:
            await read_check(request=missing_op, db=session, current_user=backup_key)
        assert "API key lacks" in str(exc_read.value)
        with pytest.raises(HTTPException) as exc_404:
            await read_check(request=missing_op, db=session, current_user=read_key)
        assert exc_404.value.status_code == 404

        write_check = require_operation_permission("server:write")
        for req in (
            missing_op,
            _FakeRequest(
                path_params={"operation_id": "missing-op"},
                method="POST",
            ),
        ):
            with pytest.raises(PermissionDenied) as exc_write:
                await write_check(request=req, db=session, current_user=read_key)
            assert "API key lacks" in str(exc_write.value)
            with pytest.raises(HTTPException) as exc_write_404:
                await write_check(request=req, db=session, current_user=write_key)
            assert exc_write_404.value.status_code == 404

        create_req = _FakeRequest(
            method="POST",
            body={"target_type": "server", "target_id": "srv-scope"},
        )
        with pytest.raises(PermissionDenied):
            await write_check(request=create_req, db=session, current_user=read_key)
        assert (
            await write_check(request=create_req, db=session, current_user=write_key)
        )["user_id"] == "u-scope-owner"


@pytest.mark.asyncio
async def test_alert_and_schedule_endpoints_enforce_scope_before_mutation() -> None:
    await _seed_owner_server()
    await seed_membership("mem-scope-admin", "srv-scope", "u-scope-owner", "server_admin")
    read_hdr = await seed_principal_api_key(
        "u-scope-owner", role="owner", permissions=["server:read"]
    )
    write_hdr = await seed_principal_api_key(
        "u-scope-owner", role="owner", permissions=["server:write"]
    )

    app, _, _, _ = build_test_app()
    async with open_test_client(app) as client:
        # Alert delete: read-only key is denied before any rule handling.
        denied_alert = await client.delete(
            "/api/v1/monitoring/alerts/rule-scope", headers=read_hdr
        )
        assert denied_alert.status_code == 403
        assert database._session_factory is not None
        async with database._session_factory() as session:
            assert await session.get(AlertRuleModel, "rule-scope") is not None

        # Schedule create/delete: read-only denied, write key succeeds.
        denied_schedule = await client.post(
            "/api/v1/schedules",
            json={
                "name": "scope-backup",
                "cron_expression": "0 3 * * *",
                "task_name": "run_backup_task",
                "params": {"server_id": "srv-scope"},
            },
            headers=read_hdr,
        )
        assert denied_schedule.status_code == 403

        created = await client.post(
            "/api/v1/schedules",
            json={
                "name": "scope-backup",
                "cron_expression": "0 3 * * *",
                "task_name": "run_backup_task",
                "params": {"server_id": "srv-scope"},
            },
            headers=write_hdr,
        )
        assert created.status_code == 201, created.text
        schedule_id = created.json()["schedule_id"]

        denied_delete = await client.delete(
            f"/api/v1/schedules/{schedule_id}", headers=read_hdr
        )
        assert denied_delete.status_code == 403

        deleted = await client.delete(
            f"/api/v1/schedules/{schedule_id}", headers=write_hdr
        )
        assert deleted.status_code == 204

        # Alert delete with the write key removes the seeded rule.
        removed = await client.delete(
            "/api/v1/monitoring/alerts/rule-scope", headers=write_hdr
        )
        assert removed.status_code == 204
        async with database._session_factory() as session:
            assert await session.get(AlertRuleModel, "rule-scope") is None


@pytest.mark.asyncio
async def test_operation_endpoints_scope_before_404() -> None:
    await _seed_owner_server()
    await seed_membership("mem-op-admin", "srv-scope", "u-scope-owner", "server_admin")
    read_hdr = await seed_principal_api_key(
        "u-scope-owner", role="owner", permissions=["server:read"]
    )
    write_hdr = await seed_principal_api_key(
        "u-scope-owner", role="owner", permissions=["server:write"]
    )
    backup_hdr = await seed_principal_api_key(
        "u-scope-owner", role="owner", permissions=["backup:read"]
    )

    app, _, _, _ = build_test_app()
    async with open_test_client(app) as client:
        # Missing operation: insufficient scope is 403, sufficient scope is 404.
        assert (
            await client.get("/api/v1/operations/missing-op", headers=backup_hdr)
        ).status_code == 403
        assert (
            await client.get("/api/v1/operations/missing-op", headers=read_hdr)
        ).status_code == 404
        assert (
            await client.post("/api/v1/operations/missing-op/cancel", headers=read_hdr)
        ).status_code == 403
        assert (
            await client.post("/api/v1/operations/missing-op/cancel", headers=write_hdr)
        ).status_code == 404
        assert (
            await client.post("/api/v1/operations/missing-op/retry", headers=read_hdr)
        ).status_code == 403
        assert (
            await client.post("/api/v1/operations/missing-op/retry", headers=write_hdr)
        ).status_code == 404

        # Create operation: read-only denied, write key creates on owned server.
        denied = await client.post(
            "/api/v1/operations",
            json={"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-scope"},
            headers=read_hdr,
        )
        assert denied.status_code == 403
        created = await client.post(
            "/api/v1/operations",
            json={"type": "BACKUP_RESTORE", "target_type": "server", "target_id": "srv-scope"},
            headers=write_hdr,
        )
        assert created.status_code == 202, created.text
        op_id = created.json()["id"]
        assert (
            await client.get(f"/api/v1/operations/{op_id}", headers=read_hdr)
        ).status_code == 200
