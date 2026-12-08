"""Test invitation lifecycle, atomic consumption, canonical links, and role isolation."""

from __future__ import annotations

import asyncio
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.event_bus import EventBus
from app.core.exceptions import InvalidValueError, PermissionDenied
from app.core.persistence.base import Base
from app.core.persistence.db import database
from app.modules.auth.application.commands.accept_invite import (
    AcceptInviteCommand,
    AcceptInviteHandler,
)
from app.modules.auth.application.commands.create_invite import (
    CreateInviteCommand,
    CreateInviteHandler,
)
from app.modules.auth.domain.aggregate import Invitation, InviteStatus
from app.modules.auth.infrastructure.models import InvitationModel, UserModel
from app.modules.auth.infrastructure.repository import SQLInvitationRepository
from tests.helpers import (
    bootstrap_and_login_owner,
    build_test_app,
    login_browser_client,
    open_test_client,
    seed_server,
    seed_user,
)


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
    async def test_invite_create_verify_accept_canonical_url_and_revoke_lifecycle(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.setenv("ONX_PANEL_ORIGIN", "https://panel.test.local")

        app, _, _, _ = build_test_app()
        async with (
            open_test_client(app) as owner_client,
            open_test_client(app) as invitee_client,
        ):
            await bootstrap_and_login_owner(
                owner_client,
                username=None,
                email="owner@example.com",
                password="OwnerPassword123!",
                display_name="Owner",
                access_mode="GLOBAL",
            )

            # Default role omits -> viewer, canonical origin invite_url uses hash fragment
            default_inv = await owner_client.post("/api/v1/invites", json={})
            assert default_inv.status_code == 201
            assert default_inv.json()["global_role"] == "viewer"
            assert default_inv.json()["invite_url"] == (
                f"https://panel.test.local/invite#token={default_inv.json()['token']}"
            )

            # Create email-scoped invite
            inv = await owner_client.post(
                "/api/v1/invites",
                json={
                    "email": "invited@example.com",
                    "global_role": "member",
                    "expires_in_hours": 24,
                },
            )
            assert inv.status_code == 201
            raw_token = inv.json()["token"]

            assert len((await owner_client.get("/api/v1/invites")).json()) == 2

            # Verify via POST only; legacy GET path must not exist
            verify = await invitee_client.post("/api/v1/invites/verify", json={"token": raw_token})
            assert verify.status_code == 200 and verify.json()["valid"] is True
            assert (await owner_client.get(f"/api/v1/invites/verify/{raw_token}")).status_code in (
                404,
                405,
            )

            # Accept invite consumes token and returns NO credential or session cookies
            acc = await invitee_client.post(
                "/api/v1/invites/accept",
                json={
                    "token": raw_token,
                    "email": "invited@example.com",
                    "password": "InvitedPassword123!",
                    "display_name": "Invited",
                },
            )
            assert acc.status_code == 201
            acc_body = acc.json()
            assert acc_body["requires_login"] is True
            assert "access_token" not in acc_body
            assert "refresh_token" not in acc_body
            assert not acc.headers.get_list("set-cookie")

            v2 = await invitee_client.post("/api/v1/invites/verify", json={"token": raw_token})
            assert v2.json()["valid"] is False

            # Revoke default invite invalidates token
            rev = await owner_client.delete(f"/api/v1/invites/{default_inv.json()['invite_id']}")
            assert rev.status_code == 204
            v3 = await invitee_client.post(
                "/api/v1/invites/verify", json={"token": default_inv.json()["token"]}
            )
            assert v3.json()["valid"] is False

    @pytest.mark.asyncio
    async def test_vps_without_panel_origin_omits_untrusted_invite_url(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.delenv("ONX_PANEL_ORIGIN", raising=False)
        app, _, _, _ = build_test_app()
        async with open_test_client(app) as owner_client:
            await bootstrap_and_login_owner(
                owner_client,
                username="vpsowner",
                password="OwnerPassword123!",
                access_mode="GLOBAL",
            )
            inv = await owner_client.post("/api/v1/invites", json={})
            assert inv.status_code == 201
            assert inv.json()["invite_url"] is None

    @pytest.mark.asyncio
    async def test_invited_member_scoped_to_target_server_and_cannot_escalate(
        self, tmp_path: Path
    ) -> None:
        await seed_server("srv-target", "Target", tmp_path / "srv-target")
        await seed_server("srv-other", "Other", tmp_path / "srv-other")

        app, _, _, _ = build_test_app()
        async with (
            open_test_client(app) as owner_client,
            open_test_client(app) as member_client,
        ):
            await bootstrap_and_login_owner(
                owner_client,
                username="owner",
                password="OwnerPassword123!",
                access_mode="GLOBAL",
            )

            inv = await owner_client.post(
                "/api/v1/invites",
                json={
                    "global_role": "member",
                    "server_id": "srv-target",
                    "server_role": "dev",
                },
            )
            assert inv.status_code == 201
            acc = await member_client.post(
                "/api/v1/invites/accept",
                json={
                    "token": inv.json()["token"],
                    "username": "devplayer",
                    "password": "DevPassword123!",
                },
            )
            assert acc.status_code == 201
            assert "access_token" not in acc.json()
            await login_browser_client(
                member_client, username="devplayer", password="DevPassword123!"
            )

            # Reaches target server console/command (command returns 404 when stopped, not 403)
            console = await member_client.get("/api/v1/servers/srv-target/console")
            assert console.status_code == 200
            assert (
                await member_client.post(
                    "/api/v1/servers/srv-target/command",
                    json={"command": "say hi"},
                )
            ).status_code == 404

            # Denied on unassigned server
            assert (await member_client.get("/api/v1/servers/srv-other/console")).status_code == 403

            # Member cannot mint owner/admin/server-admin invites
            for payload in (
                {"global_role": "owner"},
                {"global_role": "admin"},
                {"server_id": "srv-other", "server_role": "admin"},
            ):
                esc = await member_client.post("/api/v1/invites", json=payload)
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

    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_concurrent_invite_accept_single_remaining_use_commits_exactly_one_user(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "invite_race.db"
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{db_file.as_posix()}",
            connect_args={"timeout": 30.0, "check_same_thread": False},
        )

        @sa_event.listens_for(engine.sync_engine, "connect")
        def _pragma(dbapi_conn, _record) -> None:
            cur = dbapi_conn.cursor()
            try:
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.execute("PRAGMA foreign_keys=ON")
            finally:
                cur.close()

        old_engine, old_factory = database._engine, database._session_factory
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
            database._engine = engine
            database._session_factory = factory

            raw_token = "onx_invite_single_use_race_token_123456"
            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            inv_id = uuid.uuid4().hex
            async with factory() as sess:
                await SQLInvitationRepository(sess).save(
                    Invitation(
                        invitation_id=inv_id,
                        token_hash=token_hash,
                        token_prefix="onx_invi",
                        global_role="viewer",
                        max_uses=1,
                        use_count=0,
                    )
                )
                await sess.commit()

            bus = EventBus()
            handler = AcceptInviteHandler(bus)
            barrier = asyncio.Barrier(2)

            async def _attempt(username: str):
                await barrier.wait()
                try:
                    res = await handler.handle(
                        AcceptInviteCommand(
                            token=raw_token,
                            username=username,
                            password="RacePassword123!",
                        )
                    )
                    return ("ok", res.data)
                except InvalidValueError:
                    return ("rejected", None)

            r1, r2 = await asyncio.gather(_attempt("racer_one"), _attempt("racer_two"))
            outcomes = [r1[0], r2[0]]
            assert sorted(outcomes) == ["ok", "rejected"]
            winner_data = r1[1] if r1[0] == "ok" else r2[1]
            assert winner_data is not None
            assert winner_data["requires_login"] is True
            assert "access_token" not in winner_data
            assert "refresh_token" not in winner_data

            async with factory() as sess:
                users = list((await sess.execute(select(UserModel))).scalars().all())
                assert len(users) == 1
                inv_row = await sess.get(InvitationModel, inv_id)
                assert inv_row is not None
                assert inv_row.use_count == 1
                assert inv_row.status == "USED"
        finally:
            database._engine = old_engine
            database._session_factory = old_factory
            await engine.dispose()
