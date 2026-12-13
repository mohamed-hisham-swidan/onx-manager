"""Session-only API-key management and empty-scope creation rejection."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.api.v1.schemas.auth import ApiKeyCreateRequest
from app.core.exceptions import InvalidValueError
from app.modules.auth.application.commands.create_api_key import _validate_and_parse_scopes
from tests.helpers import bootstrap_and_login_owner, build_test_app, open_test_client


@pytest.mark.asyncio
async def test_api_key_management_is_session_only_including_permanent_key() -> None:
    app, _, _, _ = build_test_app()
    async with (
        open_test_client(app) as owner_client,
        open_test_client(app, include_browser_headers=False, cookies={}) as external,
    ):
        await bootstrap_and_login_owner(
            owner_client,
            username="sessowner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )

        # Session can list (empty), create, and delete keys.
        listed_empty = await owner_client.get("/api/v1/auth/api-keys")
        assert listed_empty.status_code == 200
        assert listed_empty.json() == []

        # A permanent (no-expiry) key minted from the session is a plain
        # API key afterwards: it must not manage other keys at all.
        created = await owner_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "permanent-child", "permissions": ["server:read"]},
        )
        assert created.status_code == 201, created.text
        permanent = {"Authorization": f"Bearer {created.json()['key']}"}
        permanent_id = created.json()["api_key_id"]

        second = await owner_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "second-key", "permissions": ["server:read"]},
        )
        assert second.status_code == 201
        second_id = second.json()["api_key_id"]

        for response in (
            await external.get("/api/v1/auth/api-keys", headers=permanent),
            await external.post(
                "/api/v1/auth/api-keys",
                headers=permanent,
                json={"name": "nested", "permissions": ["server:read"]},
            ),
            await external.delete(
                f"/api/v1/auth/api-keys/{second_id}", headers=permanent
            ),
            await external.delete(
                f"/api/v1/auth/api-keys/{permanent_id}", headers=permanent
            ),
        ):
            assert response.status_code == 403
            assert "onx_" not in response.text

        # Neither key was deleted or minted by the API-key caller.
        listed = await owner_client.get("/api/v1/auth/api-keys")
        assert listed.status_code == 200
        listed_ids = {k["api_key_id"] for k in listed.json()}
        assert listed_ids == {permanent_id, second_id}

        # The permanent key itself still works for ordinary scoped reads.
        assert (await external.get("/api/v1/servers", headers=permanent)).status_code == 200

        # Session delete still works.
        assert (
            await owner_client.delete(f"/api/v1/auth/api-keys/{second_id}")
        ).status_code == 204
        listed_after = await owner_client.get("/api/v1/auth/api-keys")
        assert {k["api_key_id"] for k in listed_after.json()} == {permanent_id}


@pytest.mark.asyncio
async def test_empty_permissions_rejected_by_schema_handler_and_endpoint() -> None:
    with pytest.raises(PydanticValidationError):
        ApiKeyCreateRequest(name="empty", permissions=[])

    with pytest.raises(InvalidValueError):
        _validate_and_parse_scopes([])

    app, _, _, _ = build_test_app()
    async with open_test_client(app) as owner_client:
        await bootstrap_and_login_owner(
            owner_client,
            username="emptyowner",
            password="owner-password-123",
            access_mode="GLOBAL",
        )
        res = await owner_client.post(
            "/api/v1/auth/api-keys",
            json={"name": "empty", "permissions": []},
        )
        assert res.status_code == 422
        assert "onx_" not in res.text
        assert (await owner_client.get("/api/v1/auth/api-keys")).json() == []
