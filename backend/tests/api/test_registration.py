"""Public registration: browser CSRF signals and local capability requirement."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.local_capability import (
    LOCAL_CAPABILITY_HEADER,
    issue_local_capability,
    read_local_capability,
)
from app.core.persistence.db import database
from app.modules.auth.infrastructure.models import SystemStateModel
from tests.helpers import (
    TEST_BROWSER_ORIGIN,
    browser_headers,
    build_test_app,
    open_test_client,
    seed_system_state,
)


async def _set_require_local_capability(required: bool) -> None:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        row = await session.get(SystemStateModel, "default")
        assert row is not None
        row.require_local_capability = required
        await session.commit()


@pytest.mark.asyncio
async def test_registration_browser_csrf_signals() -> None:
    await seed_system_state(initialized=True, access_mode="LOCAL")
    app, _, _, _ = build_test_app()

    # Valid browser authority (exact origin + intent) may register.
    async with open_test_client(app) as browser:
        ok = await browser.post(
            "/api/v1/users",
            json={"username": "browserok", "password": "BrowserPass123!"},
        )
        assert ok.status_code == 201, ok.text

    # Any browser signal (Origin, Cookie, Sec-Fetch-Site) without valid
    # authority is rejected before user creation.
    signal_headers: list[dict[str, str]] = [
        {"Origin": "https://evil.example.com", "X-ONX-Intent": "1"},
        {"Origin": TEST_BROWSER_ORIGIN},  # missing intent
        {"Cookie": "onx_access=forged"},
        {"Sec-Fetch-Site": "cross-site"},
    ]
    for idx, headers in enumerate(signal_headers):
        async with open_test_client(
            app, include_browser_headers=False, cookies={}, headers=headers
        ) as client:
            res = await client.post(
                "/api/v1/users",
                json={"username": f"blocked{idx}", "password": "BlockedPass123!"},
            )
            assert res.status_code == 403, (headers, res.text)

    # Non-browser callers (no signal headers) are not CSRF-challenged.
    async with open_test_client(app, include_browser_headers=False, cookies={}) as native:
        native_ok = await native.post(
            "/api/v1/users",
            json={"username": "nativeok", "password": "NativePass123!"},
        )
        assert native_ok.status_code == 201, native_ok.text

    # A blocked username was not created by the forged attempts above.
    async with open_test_client(app) as browser:
        retry = await browser.post(
            "/api/v1/users",
            json={"username": "blocked0", "password": "BlockedPass123!"},
        )
        assert retry.status_code == 201, retry.text


@pytest.mark.asyncio
async def test_registration_requires_local_capability_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    await seed_system_state(initialized=True, access_mode="LOCAL")
    await _set_require_local_capability(True)
    issue_local_capability()
    secret = read_local_capability()
    assert secret is not None

    app, _, _, _ = build_test_app()
    async with open_test_client(app) as browser:
        # Valid CSRF browser request without the capability is denied.
        missing = await browser.post(
            "/api/v1/users",
            json={"username": "nocap", "password": "NoCapPass123!"},
        )
        assert missing.status_code == 403
        assert "Local capability" in missing.text

        wrong = await browser.post(
            "/api/v1/users",
            json={"username": "wrongcap", "password": "WrongCap12345!"},
            headers={LOCAL_CAPABILITY_HEADER: "wrong-capability-value-0000000000"},
        )
        assert wrong.status_code == 403

        # Correct capability plus valid browser authority succeeds.
        ok = await browser.post(
            "/api/v1/users",
            json={"username": "withcap", "password": "WithCapPass123!"},
            headers={LOCAL_CAPABILITY_HEADER: secret, **browser_headers(TEST_BROWSER_ORIGIN)},
        )
        assert ok.status_code == 201, ok.text

    # Non-browser callers must present the capability too.
    async with open_test_client(app, include_browser_headers=False, cookies={}) as native:
        denied = await native.post(
            "/api/v1/users",
            json={"username": "nativecap", "password": "NativeCap12345!"},
        )
        assert denied.status_code == 403
        allowed = await native.post(
            "/api/v1/users",
            json={"username": "nativecap", "password": "NativeCap12345!"},
            headers={LOCAL_CAPABILITY_HEADER: secret},
        )
        assert allowed.status_code == 201, allowed.text
