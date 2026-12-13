"""``device_name`` derivation and its login/refresh session persistence.

Only recognized client/system display names are ever stored; explicit
client-supplied labels keep precedence at login, and refresh only fills a
label that is still empty.
"""

from __future__ import annotations

import pytest

from app.core.persistence.db import database
from app.core.security import hash_password
from app.modules.auth.infrastructure.models import AuthSessionModel
from app.modules.auth.infrastructure.sessions import device_name
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_browser_session,
    seed_system_state,
    seed_user,
)

CHROME_WINDOWS_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
FIREFOX_LINUX_UA = (
    "Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0"
)
SAFARI_IPHONE_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/605.1.15"
)
EDGE_MACOS_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0"
)


class TestDeviceName:
    @pytest.mark.parametrize(
        ("user_agent", "expected"),
        [
            (CHROME_WINDOWS_UA, "Chrome · Windows"),
            (FIREFOX_LINUX_UA, "Firefox · Linux"),
            (SAFARI_IPHONE_UA, "Safari · iOS"),
            (EDGE_MACOS_UA, "Edge · macOS"),
            (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "Chrome/120.0.0.0 Safari/537.36 OPR/106.0.0.0",
                "Opera · Windows",
            ),
            ("onx-manager/2.0 (Windows NT 10.0)", "ONX Desktop · Windows"),
            ("Electron/28.0 (X11; Linux x86_64)", "ONX Desktop · Linux"),
            (
                "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
                "Chrome/120.0.0.0 Mobile Safari/537.36",
                "Chrome · Android",
            ),
            (
                "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) "
                "AppleWebKit/605.1.15 Safari/605.1.15",
                "Safari · iPadOS",
            ),
            ("Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) Chrome/120.0.0.0", "Chrome · ChromeOS"),
            # Client-only and system-only still produce a display name.
            ("Firefox/121.0", "Firefox"),
            ("(Windows NT 10.0)", "Windows"),
            # Matching is case-insensitive.
            ("MOZILLA FIREFOX/121.0 ON LINUX", "Firefox · Linux"),
        ],
    )
    def test_recognized_clients_and_systems(self, user_agent: str, expected: str) -> None:
        assert device_name(user_agent) == expected

    @pytest.mark.parametrize(
        "user_agent",
        [
            None,
            "",
            "   ",
            "curl/8.5.0",
            "python-httpx/0.27.0",
            "TotallyUnknownBot/1.0 (CustomOS 9)",
            "Mozilla/5.0 (Unknown; Unknown OS) SecretMarker/1.0",
        ],
    )
    def test_unrecognized_agents_yield_none_never_raw_header(self, user_agent: str | None) -> None:
        result = device_name(user_agent)
        assert result is None
        if user_agent:
            assert user_agent[:12] not in str(result)

    def test_only_first_1024_characters_are_considered(self) -> None:
        # A recognized marker past the bound must not leak into the label.
        padded = "x" * 1030 + " Chrome/120.0.0.0 (Windows NT 10.0)"
        assert device_name(padded) is None


async def _stored_device_label(session_id: str) -> str | None:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        row = await session.get(AuthSessionModel, session_id)
        assert row is not None
        return row.device_label


class TestLoginDeviceLabel:
    @pytest.mark.asyncio
    async def test_login_falls_back_to_device_name_from_user_agent(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-dn-login",
            "dnlogin",
            role="owner",
            password_hash=hash_password("DnLoginPass123!"),
        )
        app, _, _, _ = build_test_app()

        async with open_test_client(app) as client:
            res = await client.post(
                "/api/v1/auth/login",
                headers={"User-Agent": CHROME_WINDOWS_UA},
                json={"username": "dnlogin", "password": "DnLoginPass123!"},
            )

        assert res.status_code == 200, res.text
        assert await _stored_device_label(res.json()["session_id"]) == "Chrome · Windows"

    @pytest.mark.asyncio
    async def test_login_explicit_label_wins_and_is_stripped(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-dn-explicit",
            "dnexplicit",
            role="owner",
            password_hash=hash_password("DnExplicit123!"),
        )
        app, _, _, _ = build_test_app()

        async with open_test_client(app) as client:
            res = await client.post(
                "/api/v1/auth/login",
                headers={"User-Agent": CHROME_WINDOWS_UA},
                json={
                    "username": "dnexplicit",
                    "password": "DnExplicit123!",
                    "device_label": "  My Laptop  ",
                },
            )

        assert res.status_code == 200, res.text
        assert await _stored_device_label(res.json()["session_id"]) == "My Laptop"

    @pytest.mark.asyncio
    async def test_login_whitespace_label_falls_back_and_unknown_agent_stays_none(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        await seed_user(
            "u-dn-blank",
            "dnblank",
            role="owner",
            password_hash=hash_password("DnBlankPass123!"),
        )
        app, _, _, _ = build_test_app()

        async with open_test_client(app) as client:
            res = await client.post(
                "/api/v1/auth/login",
                headers={"User-Agent": FIREFOX_LINUX_UA},
                json={
                    "username": "dnblank",
                    "password": "DnBlankPass123!",
                    "device_label": "   ",
                },
            )
            assert res.status_code == 200, res.text
            assert await _stored_device_label(res.json()["session_id"]) == "Firefox · Linux"

            res2 = await client.post(
                "/api/v1/auth/login",
                headers={"User-Agent": "curl/8.5.0"},
                json={"username": "dnblank", "password": "DnBlankPass123!"},
            )

        assert res2.status_code == 200, res2.text
        assert await _stored_device_label(res2.json()["session_id"]) is None


class TestRefreshDeviceLabel:
    @pytest.mark.asyncio
    async def test_refresh_fills_empty_label_from_user_agent(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        seeded = await seed_browser_session("u-dn-refresh", role="owner", device_label=None)
        app, _, _, _ = build_test_app()

        async with open_test_client(app, cookies=seeded["cookies"]) as client:
            res = await client.post(
                "/api/v1/auth/refresh", headers={"User-Agent": CHROME_WINDOWS_UA}
            )

        assert res.status_code == 200, res.text
        assert res.json()["session_id"] == seeded["session_id"]
        assert await _stored_device_label(seeded["session_id"]) == "Chrome · Windows"

    @pytest.mark.asyncio
    async def test_refresh_preserves_existing_label(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        seeded = await seed_browser_session(
            "u-dn-keep", role="owner", device_label="Workstation"
        )
        app, _, _, _ = build_test_app()

        async with open_test_client(app, cookies=seeded["cookies"]) as client:
            res = await client.post(
                "/api/v1/auth/refresh", headers={"User-Agent": FIREFOX_LINUX_UA}
            )

        assert res.status_code == 200, res.text
        assert await _stored_device_label(seeded["session_id"]) == "Workstation"

    @pytest.mark.asyncio
    async def test_refresh_unknown_agent_leaves_label_empty(self) -> None:
        await seed_system_state(initialized=True, access_mode="GLOBAL")
        seeded = await seed_browser_session("u-dn-unknown", role="owner", device_label=None)
        app, _, _, _ = build_test_app()

        async with open_test_client(app, cookies=seeded["cookies"]) as client:
            res = await client.post(
                "/api/v1/auth/refresh", headers={"User-Agent": "curl/8.5.0"}
            )

        assert res.status_code == 200, res.text
        assert await _stored_device_label(seeded["session_id"]) is None
