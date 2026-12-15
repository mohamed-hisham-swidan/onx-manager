"""Browser session durability, authority, refresh rotation, deadlines, and inventory."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import HTTPConnection

from app.core import config as config_mod
from app.core.browser_authority import (
    ACCESS_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
    parse_sole_host,
    resolve_request_authority,
    validate_browser_cookie_request,
    validate_browser_mutation_csrf,
    validate_local_ambient_request,
)
from app.core.config import AppSettings
from app.core.exceptions import PermissionDenied
from app.core.local_auth import ensure_local_admin_provisioned
from app.core.persistence.base import Base
from app.core.persistence.db import create_async_engine, database
from app.core.security import hash_password
from app.modules.auth.infrastructure.models import AuthSessionModel, RefreshTokenModel, UserModel
from app.modules.auth.infrastructure.sessions import (
    DEFAULT_ABSOLUTE_TTL,
    DEFAULT_IDLE_TTL,
    REMEMBER_ABSOLUTE_TTL,
    REMEMBER_IDLE_TTL,
    RotationOutcome,
    issue_session,
    load_active_session,
    rotate_session,
    touch_session,
)
from tests.helpers import (
    TEST_BROWSER_ORIGIN,
    build_test_app,
    login_browser_client,
    open_local_test_client,
    open_test_client,
    seed_browser_session,
    seed_system_state,
    seed_user,
)


def _make_conn(
    *,
    method: str = "POST",
    scheme: str = "https",
    client: tuple[str, int] = ("127.0.0.1", 50000),
    headers: list[tuple[bytes, bytes]],
) -> HTTPConnection:
    return HTTPConnection(
        {
            "type": "http",
            "method": method,
            "scheme": scheme,
            "path": "/api/v1/auth/login",
            "query_string": b"",
            "client": client,
            "headers": headers,
        }
    )


class TestBrowserAuthorityAndCsrf:
    def test_host_origin_forwarded_and_port_validations_fail_closed(self) -> None:
        vps_cfg = AppSettings(deployment_profile="vps", panel_origin="https://panel.example.com")
        local_cfg = AppSettings(deployment_profile="local", panel_bind_host="127.0.0.1")

        # Duplicate and malformed Host headers rejected
        dup_host = _make_conn(
            headers=[
                (b"host", b"panel.example.com"),
                (b"host", b"evil.example.com"),
                (b"origin", b"https://panel.example.com"),
                (b"x-onx-intent", b"1"),
            ]
        )
        assert parse_sole_host(dup_host) is None
        assert resolve_request_authority(dup_host, vps_cfg) is None
        with pytest.raises(PermissionDenied):
            validate_browser_mutation_csrf(dup_host, vps_cfg)

        for bad_host in (b"", b"panel.example.com:99999", b"user@panel.example.com", b"a,b"):
            conn = _make_conn(
                headers=[
                    (b"host", bad_host),
                    (b"origin", b"https://panel.example.com"),
                    (b"x-onx-intent", b"1"),
                ]
            )
            assert parse_sole_host(conn) is None
            with pytest.raises(PermissionDenied):
                validate_browser_mutation_csrf(conn, vps_cfg)

        # Foreign, null, and absent Origin on mutation denied
        for bad_origin_headers in (
            [(b"host", b"panel.example.com"), (b"x-onx-intent", b"1")],
            [
                (b"host", b"panel.example.com"),
                (b"origin", b"null"),
                (b"x-onx-intent", b"1"),
            ],
            [
                (b"host", b"panel.example.com"),
                (b"origin", b"https://evil.example.com"),
                (b"x-onx-intent", b"1"),
            ],
            [
                (b"host", b"panel.example.com"),
                (b"origin", b"https://panel.example.com"),
            ],
        ):
            conn = _make_conn(headers=bad_origin_headers)
            with pytest.raises(PermissionDenied):
                validate_browser_mutation_csrf(conn, vps_cfg)

        # Plain HTTP denied in VPS profile
        http_vps = _make_conn(
            scheme="http",
            headers=[
                (b"host", b"panel.example.com"),
                (b"origin", b"http://panel.example.com"),
                (b"x-onx-intent", b"1"),
            ],
        )
        with pytest.raises(PermissionDenied):
            validate_browser_mutation_csrf(http_vps, vps_cfg)

        # Local ambient rejects forwarded headers and wrong port
        for bad_local in (
            [
                (b"host", b"127.0.0.1:8000"),
                (b"x-forwarded-for", b"127.0.0.1"),
                (b"x-onx-intent", b"1"),
                (b"sec-fetch-site", b"same-origin"),
            ],
            [
                (b"host", b"127.0.0.1:8000"),
                (b"forwarded", b"for=127.0.0.1"),
                (b"x-onx-intent", b"1"),
                (b"sec-fetch-site", b"same-origin"),
            ],
            [
                (b"host", b"127.0.0.1:9999"),
                (b"x-onx-intent", b"1"),
                (b"sec-fetch-site", b"same-origin"),
            ],
        ):
            conn = _make_conn(method="GET", scheme="http", headers=bad_local)
            assert validate_local_ambient_request(conn, local_cfg) is None

        # Legitimate browser GET without Origin + same-origin Fetch Metadata + X-ONX-Intent works
        good_local_get = _make_conn(
            method="GET",
            scheme="http",
            headers=[
                (b"host", b"127.0.0.1:8000"),
                (b"x-onx-intent", b"1"),
                (b"sec-fetch-site", b"same-origin"),
            ],
        )
        auth = validate_local_ambient_request(good_local_get, local_cfg)
        assert auth is not None and auth.canonical_origin == "http://127.0.0.1:8000"

        # Cookie-authenticated GET without Origin is allowed on valid authority
        good_cookie_get = _make_conn(
            method="GET",
            scheme="https",
            headers=[
                (b"host", b"panel.example.com"),
                (b"sec-fetch-site", b"same-origin"),
                (b"x-onx-intent", b"1"),
            ],
        )
        cookie_auth = validate_browser_cookie_request(good_cookie_get, vps_cfg)
        assert cookie_auth.canonical_origin == "https://panel.example.com"

    @pytest.mark.asyncio
    async def test_http_csrf_and_local_get_without_origin_and_db_unavailable_fail_closed(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-csrf",
            "csrfuser",
            role="owner",
            password_hash=hash_password("CsrfPass123!"),
        )
        app, _, _, _ = build_test_app()

        # Login with foreign/missing Origin or missing Intent -> 403
        async with open_test_client(app, include_browser_headers=False) as raw:
            for bad_headers in (
                {"Origin": "https://evil.test.local", "X-ONX-Intent": "1"},
                {"Origin": "null", "X-ONX-Intent": "1"},
                {"X-ONX-Intent": "1"},
                {"Origin": TEST_BROWSER_ORIGIN},
            ):
                res = await raw.post(
                    "/api/v1/auth/login",
                    headers=bad_headers,
                    json={"username": "csrfuser", "password": "CsrfPass123!"},
                )
                assert res.status_code == 403

        # Legitimate cookie GET without Origin + Sec-Fetch-Site: same-origin + X-ONX-Intent works
        session_info = await seed_browser_session("u-csrf", role="owner")
        async with open_test_client(
            app,
            include_browser_headers=False,
            cookies=session_info["cookies"],
        ) as cookie_client:
            ok_get = await cookie_client.get(
                "/api/v1/servers",
                headers={"Sec-Fetch-Site": "same-origin", "X-ONX-Intent": "1"},
            )
            assert ok_get.status_code == 200

            # DB uninitialized fails closed with 503
            monkeypatch.setattr(database, "_session_factory", None)
            db_down = await cookie_client.get(
                "/api/v1/servers",
                headers={"Sec-Fetch-Site": "same-origin", "X-ONX-Intent": "1"},
            )
            assert db_down.status_code == 503

    @pytest.mark.asyncio
    async def test_local_zero_login_get_without_origin_works(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
        monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_PORT", None)

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            await ensure_local_admin_provisioned(sess)
            await sess.commit()

        app, _, _, _ = build_test_app()
        async with open_local_test_client(app, include_origin=False) as local_get:
            res = await local_get.get("/api/v1/auth/me")
            assert res.status_code == 200
            assert res.json()["username"] == "local-admin"


class TestFileSqliteRotationConcurrencyAndLimits:
    @pytest.mark.no_isolated_db
    @pytest.mark.asyncio
    async def test_concurrent_refresh_rotation_and_reuse_revokes_family_durably(
        self, tmp_path: Path
    ) -> None:
        db_file = tmp_path / "sessions_concurrent.db"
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

        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

            t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
            async with factory() as sess:
                sess.add(
                    UserModel(
                        id="u-rot",
                        username="rotuser",
                        email="rot@test.local",
                        display_name="Rot User",
                        password_hash="h",
                        is_active=True,
                        denied_permissions=[],
                        all_servers_access=False,
                        created_at=t0,
                        updated_at=t0,
                    )
                )
                await sess.flush()
                auth_session, raw_tok_1 = await issue_session(
                    sess,
                    "u-rot",
                    remember_me=False,
                    device_label="Laptop",
                    now=t0,
                )
                session_id = auth_session.id
                await sess.commit()

            # Two concurrent connections race to rotate the exact same refresh token
            barrier = asyncio.Barrier(2)

            async def _race_rotate():
                async with factory() as s:
                    await barrier.wait()
                    res = await rotate_session(s, raw_tok_1, now=t0 + timedelta(minutes=5))
                    await s.commit()
                    return res

            r1, r2 = await asyncio.gather(_race_rotate(), _race_rotate())
            outcomes = sorted([r1.outcome.value, r2.outcome.value])
            assert outcomes.count(RotationOutcome.ROTATED.value) == 1
            winner = r1 if r1.outcome == RotationOutcome.ROTATED else r2
            assert winner.next_raw_token is not None and winner.next_raw_token != raw_tok_1

            # Ensure a fresh session for explicit sequential reuse-revocation proof
            async with factory() as sess:
                s2, tok_a = await issue_session(
                    sess,
                    "u-rot",
                    remember_me=False,
                    device_label="Desktop",
                    now=t0,
                )
                s2_id = s2.id
                await sess.commit()

            async with factory() as sess:
                rot = await rotate_session(sess, tok_a, now=t0 + timedelta(minutes=10))
                assert rot.outcome == RotationOutcome.ROTATED
                tok_b = rot.next_raw_token
                assert tok_b is not None
                await sess.commit()

            # Reusing a consumed token before absolute expiry durably revokes the family.
            async with factory() as sess:
                reuse = await rotate_session(sess, tok_a, now=t0 + timedelta(minutes=11))
                assert reuse.outcome == RotationOutcome.REUSE
                assert reuse.session_id == s2_id
                assert reuse.user_id == "u-rot"
                await sess.commit()

            async with factory() as sess:
                fam_session = await sess.get(AuthSessionModel, s2_id)
                assert fam_session is not None and fam_session.revoked_at is not None
                fam_tokens = (
                    (
                        await sess.execute(
                            select(RefreshTokenModel).where(RefreshTokenModel.session_id == s2_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                assert len(fam_tokens) == 2
                assert all(t.is_revoked for t in fam_tokens)
                # Successor token tok_b is also denied
                denied = await rotate_session(sess, tok_b, now=t0 + timedelta(minutes=12))
                assert denied.outcome == RotationOutcome.DENIED

                # Confirm the first raced family also has durable state
                assert (await sess.get(AuthSessionModel, session_id)) is not None
        finally:
            await engine.dispose()

    @pytest.mark.asyncio
    async def test_exact_idle_and_absolute_limits_for_standard_and_remember_me(self) -> None:
        await seed_user("u-limits", "limituser", role="viewer")
        t0 = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)

        assert database._session_factory is not None
        async with database._session_factory() as sess:
            std_session, std_tok = await issue_session(
                sess, "u-limits", remember_me=False, device_label="Std", now=t0
            )
            rem_session, _rem_tok = await issue_session(
                sess, "u-limits", remember_me=True, device_label="Rem", now=t0
            )
            assert std_session.idle_expires_at == t0 + DEFAULT_IDLE_TTL
            assert std_session.absolute_expires_at == t0 + DEFAULT_ABSOLUTE_TTL
            assert rem_session.idle_expires_at == t0 + REMEMBER_IDLE_TTL
            assert rem_session.absolute_expires_at == t0 + REMEMBER_ABSOLUTE_TTL
            await sess.commit()

            # Standard: active 1s before idle limit, expired at exact idle limit
            assert (
                await load_active_session(
                    sess, std_session.id, now=t0 + DEFAULT_IDLE_TTL - timedelta(seconds=1)
                )
                is not None
            )
            assert (
                await load_active_session(sess, std_session.id, now=t0 + DEFAULT_IDLE_TTL) is None
            )

            # Touching near absolute limit clamps idle_expires_at to absolute_expires_at
            touched = await touch_session(
                sess, std_session.id, now=t0 + timedelta(hours=11)
            )
            assert touched is True
            touched2 = await touch_session(
                sess, std_session.id, now=t0 + timedelta(hours=20)
            )
            assert touched2 is True
            await sess.commit()

            refreshed = await sess.get(AuthSessionModel, std_session.id, populate_existing=True)
            assert refreshed is not None
            assert refreshed.idle_expires_at.replace(tzinfo=UTC) == t0 + DEFAULT_ABSOLUTE_TTL
            # At exact absolute limit -> expired
            assert (
                await load_active_session(sess, std_session.id, now=t0 + DEFAULT_ABSOLUTE_TTL)
                is None
            )

            # Remember-me: active at 13d, expired at exact 14d idle limit; clamped at 30d absolute
            assert (
                await load_active_session(
                    sess, rem_session.id, now=t0 + REMEMBER_IDLE_TTL - timedelta(seconds=1)
                )
                is not None
            )
            assert (
                await load_active_session(sess, rem_session.id, now=t0 + REMEMBER_IDLE_TTL) is None
            )
            assert await touch_session(sess, rem_session.id, now=t0 + timedelta(days=10)) is True
            assert await touch_session(sess, rem_session.id, now=t0 + timedelta(days=22)) is True
            await sess.commit()
            rem_loaded = await sess.get(AuthSessionModel, rem_session.id, populate_existing=True)
            assert rem_loaded is not None
            assert rem_loaded.idle_expires_at.replace(tzinfo=UTC) == t0 + REMEMBER_ABSOLUTE_TTL
            assert (
                await load_active_session(sess, rem_session.id, now=t0 + REMEMBER_ABSOLUTE_TTL)
                is None
            )
            # Standard refresh token after absolute expiry is denied (not reuse)
            expired_rot = await rotate_session(
                sess, std_tok, now=t0 + DEFAULT_ABSOLUTE_TTL + timedelta(seconds=1)
            )
            assert expired_rot.outcome == RotationOutcome.DENIED


class TestPollNonExtensionDeactivationAndSessionInventory:
    @pytest.mark.asyncio
    async def test_poll_requests_do_not_extend_idle_but_mutations_do(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-idle",
            "idleowner",
            role="owner",
            password_hash=hash_password("IdleOwner123!"),
        )
        app, _, _, _ = build_test_app()

        async with open_test_client(app) as client:
            login_data = await login_browser_client(
                client, username="idleowner", password="IdleOwner123!"
            )
            sid = login_data["session_id"]

            # Backdate last_activity_at and idle_expires_at slightly so any touch is observable
            assert database._session_factory is not None
            past_activity = datetime.now(UTC) - timedelta(hours=2)
            past_idle = past_activity + DEFAULT_IDLE_TTL
            async with database._session_factory() as sess:
                row = await sess.get(AuthSessionModel, sid)
                assert row is not None
                row.last_activity_at = past_activity
                row.idle_expires_at = past_idle
                await sess.commit()

            # Poll / safe GET / ws-ticket / refresh must NOT extend idle_expires_at
            assert (await client.get("/api/v1/servers")).status_code == 200
            assert (await client.get("/api/v1/auth/me")).status_code == 200
            assert (await client.post("/api/v1/ws/ticket")).status_code == 200
            assert (await client.post("/api/v1/auth/refresh")).status_code == 200

            async with database._session_factory() as sess:
                after_polls = await sess.get(AuthSessionModel, sid)
                assert after_polls is not None
                assert after_polls.idle_expires_at.replace(tzinfo=UTC) == past_idle

            # Meaningful authorized browser mutation DOES extend idle_expires_at
            mut = await client.post(
                "/api/v1/auth/api-keys",
                json={"name": "touch-test", "permissions": ["server:read"]},
            )
            assert mut.status_code == 201

            async with database._session_factory() as sess:
                after_mut = await sess.get(AuthSessionModel, sid)
                assert after_mut is not None
                assert after_mut.idle_expires_at.replace(tzinfo=UTC) > past_idle

    @pytest.mark.asyncio
    async def test_deactivation_immediately_rejects_active_access_cookie(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-act-owner",
            "actowner",
            role="owner",
            password_hash=hash_password("OwnerPass123!"),
        )
        await seed_user(
            "u-target",
            "targetuser",
            role="viewer",
            password_hash=hash_password("TargetPass123!"),
        )
        app, _, _, _ = build_test_app()

        async with (
            open_test_client(app) as owner_client,
            open_test_client(app) as target_client,
        ):
            await login_browser_client(
                owner_client, username="actowner", password="OwnerPass123!"
            )
            await login_browser_client(
                target_client, username="targetuser", password="TargetPass123!"
            )
            assert (await target_client.get("/api/v1/auth/me")).status_code == 200

            deact = await owner_client.patch(
                "/api/v1/users/u-target",
                json={"is_active": False},
            )
            assert deact.status_code == 200

            # Even with the prior valid access cookie still in the jar, immediate 401
            assert (await target_client.get("/api/v1/auth/me")).status_code == 401
            assert (await target_client.post("/api/v1/auth/refresh")).status_code == 401

    @pytest.mark.asyncio
    async def test_session_inventory_ownership_nonsecret_and_revoke_others(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-alice",
            "alice",
            role="owner",
            password_hash=hash_password("AlicePass123!"),
        )
        await seed_user(
            "u-bob",
            "bob",
            role="viewer",
            password_hash=hash_password("BobPass123!"),
        )
        app, _, _, _ = build_test_app()

        async with (
            open_test_client(app) as alice_1,
            open_test_client(app) as alice_2,
            open_test_client(app) as bob_1,
        ):
            a1 = await login_browser_client(
                alice_1,
                username="alice",
                password="AlicePass123!",
                device_label="Alice Chrome",
            )
            a2 = await login_browser_client(
                alice_2,
                username="alice",
                password="AlicePass123!",
                device_label="Alice Firefox",
                remember_me=True,
            )
            b1 = await login_browser_client(
                bob_1,
                username="bob",
                password="BobPass123!",
                device_label="Bob Safari",
            )

            # Inventory lists only Alice's sessions, marks current accurately, exposes no secrets
            inv_res = await alice_1.get("/api/v1/auth/sessions")
            assert inv_res.status_code == 200
            items = inv_res.json()
            assert {item["session_id"] for item in items} == {a1["session_id"], a2["session_id"]}
            assert b1["session_id"] not in {item["session_id"] for item in items}
            for item in items:
                assert item["current"] is (item["session_id"] == a1["session_id"])
                for secret_field in ("token", "token_hash", "access_token", "refresh_token"):
                    assert secret_field not in item

            # Cross-user revoke returns 404 and leaves Bob's session intact
            assert (
                await alice_1.delete(f"/api/v1/auth/sessions/{b1['session_id']}")
            ).status_code == 404
            assert (await bob_1.get("/api/v1/auth/me")).status_code == 200

            # Revoke-others revokes Alice's second session while keeping Alice's first session live
            rev_others = await alice_1.post("/api/v1/auth/sessions/revoke-others")
            assert rev_others.status_code == 200
            assert rev_others.json()["revoked_count"] == 1
            assert (await alice_1.get("/api/v1/auth/me")).status_code == 200
            assert (await alice_2.get("/api/v1/auth/me")).status_code == 401
            assert (await bob_1.get("/api/v1/auth/me")).status_code == 200

            # Self-revoke clears cookies and invalidates current session
            self_rev = await alice_1.delete(f"/api/v1/auth/sessions/{a1['session_id']}")
            assert self_rev.status_code == 204
            assert (await alice_1.get("/api/v1/auth/me")).status_code == 401

    @pytest.mark.asyncio
    async def test_relogin_revokes_superseded_browser_session(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-relogin",
            "relogin_user",
            role="owner",
            password_hash=hash_password("ReloginPass123!"),
        )
        app, _, _, _ = build_test_app()

        async with (
            open_test_client(app) as device_1,
            open_test_client(app) as device_2,
            open_test_client(app) as replay_client,
        ):
            s1 = await login_browser_client(
                device_1,
                username="relogin_user",
                password="ReloginPass123!",
                remember_me=True,
                device_label="ONX Desktop · Linux",
            )
            s1_access = device_1.cookies.get(ACCESS_COOKIE_NAME)
            s1_refresh = device_1.cookies.get(REFRESH_COOKIE_NAME)
            assert s1_access and s1_refresh

            s2 = await login_browser_client(
                device_2,
                username="relogin_user",
                password="ReloginPass123!",
                remember_me=True,
                device_label="Firefox · Linux",
            )

            # Failed re-login with existing cookies must NOT revoke s1.
            bad_login = await device_1.post(
                "/api/v1/auth/login",
                json={
                    "username": "relogin_user",
                    "password": "WrongPassword999!",
                    "remember_me": True,
                },
            )
            assert bad_login.status_code == 401
            assert (await device_1.get("/api/v1/auth/me")).status_code == 200

            # Successful re-login from the same browser revokes s1 and keeps s2 intact.
            s3 = await login_browser_client(
                device_1,
                username="relogin_user",
                password="ReloginPass123!",
                remember_me=True,
                device_label="ONX Desktop · Linux",
            )
            assert s3["session_id"] != s1["session_id"]
            assert s3["remember_me"] is True

            inv = await device_1.get("/api/v1/auth/sessions")
            assert inv.status_code == 200
            session_ids = {item["session_id"] for item in inv.json()}
            assert session_ids == {s3["session_id"], s2["session_id"]}
            assert s1["session_id"] not in session_ids

            # Superseded s1 cookies are immediately rejected.
            assert (
                await replay_client.get(
                    "/api/v1/auth/me",
                    cookies={ACCESS_COOKIE_NAME: s1_access},
                )
            ).status_code == 401
            assert (
                await replay_client.post(
                    "/api/v1/auth/refresh",
                    cookies={REFRESH_COOKIE_NAME: s1_refresh},
                )
            ).status_code == 401

            # Other device's session remains active.
            assert (await device_2.get("/api/v1/auth/me")).status_code == 200
