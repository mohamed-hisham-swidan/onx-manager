"""Invitation domain lifecycle, atomic consume, API flow, and privilege-escalation tests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, PermissionDenied
from app.core.persistence.db import database
from app.modules.auth.application.commands.create_invite import (
    CreateInviteCommand,
    CreateInviteHandler,
)
from app.modules.auth.domain.aggregate import Invitation, InviteStatus
from app.modules.auth.infrastructure.repository import SQLInvitationRepository
from tests.helpers import open_test_client, seed_server, seed_user


class TestInvitationDomainAndRepository:
    def test_validity_expiration_consume_and_revoke(self) -> None:
        inv = Invitation(
            invitation_id=uuid.uuid4().hex,
            token_hash="h1",
            token_prefix="mcis_1",
            max_uses=1,
            use_count=0,
        )
        assert inv.is_valid is True and inv.is_expired is False

        inv.consume()
        assert inv.use_count == 1 and inv.status == InviteStatus.USED and inv.is_valid is False
        with pytest.raises(InvalidValueError):
            inv.consume()

        expired = Invitation(
            invitation_id=uuid.uuid4().hex,
            token_hash="h2",
            token_prefix="mcis_2",
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        assert expired.is_expired is True and expired.is_valid is False

        revoked = Invitation(invitation_id=uuid.uuid4().hex, token_hash="h3", token_prefix="mcis_3")
        revoked.revoke()
        assert revoked.status == InviteStatus.REVOKED and revoked.is_valid is False

    @pytest.mark.asyncio
    async def test_repository_crud_and_atomic_consume(self) -> None:
        assert database._session_factory is not None
        async with database._session_factory() as session:
            repo = SQLInvitationRepository(session)
            inv_id = uuid.uuid4().hex
            inv = Invitation(
                invitation_id=inv_id,
                token_hash="hash_atomic_123",
                token_prefix="mcis_abc",
                email="invitee@example.com",
                global_role="member",
                max_uses=1,
            )
            await repo.save(inv)
            await session.commit()

            assert (await repo.get(inv_id)) is not None
            assert (await repo.get_by_token_hash("hash_atomic_123")).invitation_id == inv_id
            assert any(i.invitation_id == inv_id for i in await repo.list())

            assert await repo.atomic_consume(inv_id) is True
            await session.commit()
            assert await repo.atomic_consume(inv_id) is False


class TestInvitationApiAndIsolation:
    @pytest.mark.asyncio
    async def test_invite_create_verify_accept_and_revoke_lifecycle(self) -> None:
        from app.core.bootstrap_token import bootstrap_token_manager

        token = bootstrap_token_manager.ensure_token(None, initialized=False)
        async with open_test_client() as client:
            boot = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "email": "owner@example.com",
                    "password": "OwnerPassword123!",
                    "display_name": "Owner",
                    "access_mode": "GLOBAL",
                    "bootstrap_token": token,
                },
            )
            owner_hdr = {"Authorization": f"Bearer {boot.json()['access_token']}"}

            # Default role omits -> viewer
            default_inv = await client.post("/api/v1/invites", json={}, headers=owner_hdr)
            assert default_inv.status_code == 201
            assert default_inv.json()["global_role"] == "viewer"

            # Create email-scoped invite
            inv = await client.post(
                "/api/v1/invites",
                json={
                    "email": "invited@example.com",
                    "global_role": "member",
                    "expires_in_hours": 24,
                },
                headers=owner_hdr,
            )
            assert inv.status_code == 201
            raw_token = inv.json()["token"]

            assert len((await client.get("/api/v1/invites", headers=owner_hdr)).json()) == 2

            # Verify via POST only; legacy GET path must not exist
            verify = await client.post("/api/v1/invites/verify", json={"token": raw_token})
            assert verify.status_code == 200 and verify.json()["valid"] is True
            assert (
                await client.get(f"/api/v1/invites/verify/{raw_token}", headers=owner_hdr)
            ).status_code in (404, 405)

            # Accept invite consumes token
            acc = await client.post(
                "/api/v1/invites/accept",
                json={
                    "token": raw_token,
                    "email": "invited@example.com",
                    "password": "InvitedPassword123!",
                    "display_name": "Invited",
                },
            )
            assert acc.status_code == 201 and "access_token" in acc.json()
            v2 = await client.post("/api/v1/invites/verify", json={"token": raw_token})
            assert v2.json()["valid"] is False

            # Revoke default invite invalidates token
            rev = await client.delete(
                f"/api/v1/invites/{default_inv.json()['invite_id']}", headers=owner_hdr
            )
            assert rev.status_code == 204
            v3 = await client.post(
                "/api/v1/invites/verify", json={"token": default_inv.json()["token"]}
            )
            assert v3.json()["valid"] is False

    @pytest.mark.asyncio
    async def test_invited_member_scoped_to_target_server_and_cannot_escalate(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-target", "Target", tmp_path / "srv-target")
        await seed_server("srv-other", "Other", tmp_path / "srv-other")

        from app.core.bootstrap_token import bootstrap_token_manager

        token = bootstrap_token_manager.ensure_token(None, initialized=False)
        async with open_test_client() as client:
            boot = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "owner",
                    "password": "OwnerPassword123!",
                    "access_mode": "GLOBAL",
                    "bootstrap_token": token,
                },
            )
            owner_hdr = {"Authorization": f"Bearer {boot.json()['access_token']}"}

            inv = await client.post(
                "/api/v1/invites",
                json={
                    "global_role": "member",
                    "server_id": "srv-target",
                    "server_role": "dev",
                },
                headers=owner_hdr,
            )
            assert inv.status_code == 201
            acc = await client.post(
                "/api/v1/invites/accept",
                json={
                    "token": inv.json()["token"],
                    "username": "devplayer",
                    "password": "DevPassword123!",
                },
            )
            assert acc.status_code == 201
            member_hdr = {"Authorization": f"Bearer {acc.json()['access_token']}"}

            # Reaches target server console/command (command returns 404 when stopped, not 403)
            assert (
                await client.get("/api/v1/servers/srv-target/console", headers=member_hdr)
            ).status_code == 200
            assert (
                await client.post(
                    "/api/v1/servers/srv-target/command",
                    json={"command": "say hi"},
                    headers=member_hdr,
                )
            ).status_code == 404

            # Denied on unassigned server
            assert (
                await client.get("/api/v1/servers/srv-other/console", headers=member_hdr)
            ).status_code == 403

            # Member cannot mint owner/admin/server-admin invites
            for payload in (
                {"global_role": "owner"},
                {"global_role": "admin"},
                {"server_id": "srv-other", "server_role": "admin"},
            ):
                esc = await client.post("/api/v1/invites", json=payload, headers=member_hdr)
                assert esc.status_code in (403, 404, 422)

    @pytest.mark.asyncio
    async def test_unprivileged_command_rejects_global_and_unknown_roles(self) -> None:
        await seed_user("u-member", "member1", role="member")
        handler = CreateInviteHandler(EventBus())
        with pytest.raises(PermissionDenied):
            await handler.handle(
                CreateInviteCommand(creator_id="u-member", global_role="member", server_id=None)
            )
        with pytest.raises(InvalidValueError):
            await handler.handle(
                CreateInviteCommand(creator_id="u-member", global_role="superadmin", server_id=None)
            )
