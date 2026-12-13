"""User-management privilege ceiling for API-key callers."""

from __future__ import annotations

import pytest

from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_api_key,
    seed_server,
    seed_user,
)


@pytest.mark.asyncio
async def test_user_write_key_cannot_manage_admins_fleet_or_unheld_scope() -> None:
    await seed_user("u-priv-admin", "privadmin", role="admin")
    await seed_user("u-priv-target-admin", "targetadmin", role="admin")
    await seed_user("u-priv-viewer", "targetviewer", role="viewer")
    await seed_server("srv-priv", "Priv Server", None, owner_id="u-priv-target-admin")

    limited_hdr = await seed_api_key("u-priv-admin", ["user:write"])
    app, _, _, _ = build_test_app()
    async with open_test_client(app, include_browser_headers=False, cookies={}) as client:
        # Creating an admin, a fleet-wide user, a server_admin without the
        # write scope, or granting an unassigned server all exceed the key.
        for payload in (
            {
                "username": "newadmin",
                "password": "NewAdminPass123!",
                "role": "admin",
            },
            {
                "username": "newfleet",
                "password": "NewFleetPass123!",
                "role": "viewer",
                "all_servers_access": True,
            },
            {
                "username": "newserveradmin",
                "password": "NewServerPass123!",
                "role": "server_admin",
            },
            {
                "username": "newassigned",
                "password": "NewAssigned123!",
                "role": "viewer",
                "server_ids": ["srv-priv"],
            },
            {
                "username": "newowner",
                "password": "NewOwnerPass123!",
                "role": "owner",
            },
        ):
            res = await client.post("/api/v1/users/manage", json=payload, headers=limited_hdr)
            assert res.status_code == 403, (payload["username"], res.text)

        # Updating access: admin target, promoting to admin, fleet access,
        # and unassigned servers are all denied for this key.
        for user_id, payload in (
            (
                "u-priv-target-admin",
                {"role": "viewer", "server_ids": [], "all_servers_access": False},
            ),
            (
                "u-priv-viewer",
                {"role": "admin", "server_ids": [], "all_servers_access": False},
            ),
            (
                "u-priv-viewer",
                {"role": "viewer", "server_ids": [], "all_servers_access": True},
            ),
            (
                "u-priv-viewer",
                {"role": "viewer", "server_ids": ["srv-priv"], "all_servers_access": False},
            ),
            (
                "u-priv-viewer",
                {"role": "server_admin", "server_ids": [], "all_servers_access": False},
            ),
        ):
            res = await client.put(
                f"/api/v1/users/{user_id}/access", json=payload, headers=limited_hdr
            )
            assert res.status_code == 403, (user_id, payload, res.text)

        # Profile update of an admin account is also beyond a user:write key
        # that does not present admin:full.
        res = await client.patch(
            "/api/v1/users/u-priv-target-admin",
            json={"display_name": "Hijacked"},
            headers=limited_hdr,
        )
        assert res.status_code == 403


@pytest.mark.asyncio
async def test_user_write_key_with_canonical_scope_can_manage_viewer() -> None:
    await seed_user("u-priv-admin2", "privadmin2", role="admin")
    await seed_user("u-priv-viewer2", "targetviewer2", role="viewer")
    await seed_server("srv-priv2", "Priv2", None, owner_id="u-priv-admin2")

    # Held scopes cover the canonical viewer role and the assigned server:
    # actor owns srv-priv2, so granting that one server is within authority.
    canonical = [
        "user:write",
        "server:read",
        "backup:read",
        "plugin:read",
        "server:version:read",
    ]
    key_hdr = await seed_api_key("u-priv-admin2", canonical)
    app, _, _, _ = build_test_app()
    async with open_test_client(app, include_browser_headers=False, cookies={}) as client:
        created = await client.post(
            "/api/v1/users/manage",
            json={
                "username": "managedviewer",
                "password": "ManagedPass123!",
                "role": "viewer",
                "server_ids": ["srv-priv2"],
                "all_servers_access": False,
            },
            headers=key_hdr,
        )
        assert created.status_code == 201, created.text
        assert created.json()["username"] == "managedviewer"

        updated = await client.put(
            "/api/v1/users/u-priv-viewer2/access",
            json={"role": "viewer", "server_ids": ["srv-priv2"], "all_servers_access": False},
            headers=key_hdr,
        )
        assert updated.status_code == 200, updated.text
