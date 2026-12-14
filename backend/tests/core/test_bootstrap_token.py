"""Tests for the time-limited one-time VPS bootstrap token security gate."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from app.core import bootstrap_token as bootstrap_token_mod
from app.core import config as config_mod
from app.core.bootstrap_token import (
    BootstrapTokenManager,
    bootstrap_token_manager,
    resolve_bootstrap_token_path,
)
from app.core.config import AppSettings
from tests.helpers import open_test_client


class TestBootstrapTokenManagerUnit:
    def test_is_required_matrix(self, monkeypatch: pytest.MonkeyPatch) -> None:
        mgr = BootstrapTokenManager()
        monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
        monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)

        vps_cfg = AppSettings(deployment_profile="vps", panel_bind_host="127.0.0.1")
        assert mgr.is_required(vps_cfg, initialized=False) is True
        assert mgr.is_required(vps_cfg, initialized=True) is False

        local_loopback = AppSettings(deployment_profile="local", panel_bind_host="127.0.0.1")
        assert mgr.is_required(local_loopback, initialized=False) is False
        assert mgr.is_required(local_loopback, initialized=True) is False

        local_wildcard = AppSettings(deployment_profile="local", panel_bind_host="0.0.0.0")
        assert mgr.is_required(local_wildcard, initialized=False) is True
        assert mgr.is_required(local_wildcard, initialized=True) is False

    def test_ensure_token_persists_0600_logs_banner_and_is_stable_until_consumed(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        mgr = BootstrapTokenManager()
        key_path = tmp_path / "cfg" / "jwt_private_key.pem"
        cfg = AppSettings(
            deployment_profile="vps",
            jwt_private_key_path=str(key_path),
            bootstrap_token_ttl_seconds=1800,
        )

        with caplog.at_level(logging.WARNING, logger="app.core.bootstrap_token"):
            token1 = mgr.ensure_token(cfg, initialized=False)
            token2 = mgr.ensure_token(cfg, initialized=False)

        assert token1 is not None
        assert len(token1) >= 24
        assert token2 == token1

        token_file = tmp_path / "cfg" / ".bootstrap_token"
        assert token_file.exists()
        assert token_file.read_text(encoding="utf-8").strip() == token1
        if os.name == "posix":
            assert (token_file.stat().st_mode & 0o777) == 0o600

        assert token1 in caplog.text
        assert "30 minutes" in caplog.text
        assert "restart ONX Manager" in caplog.text

        assert mgr.verify(token1, settings=cfg, initialized=False) == (True, None)
        assert mgr.verify(f"  {token1}  ", settings=cfg, initialized=False) == (True, None)
        assert mgr.verify("wrong", settings=cfg, initialized=False) == (
            False,
            "INVALID_BOOTSTRAP_TOKEN",
        )
        assert mgr.verify(None, settings=cfg, initialized=False) == (
            False,
            "INVALID_BOOTSTRAP_TOKEN",
        )

        mgr.consume()
        assert not token_file.exists()

    def test_ensure_token_cleans_up_stale_file_when_initialized(self, tmp_path: Path) -> None:
        mgr = BootstrapTokenManager()
        key_path = tmp_path / "cfg" / "jwt_private_key.pem"
        cfg = AppSettings(deployment_profile="vps", jwt_private_key_path=str(key_path))
        stale_file = tmp_path / "cfg" / ".bootstrap_token"
        stale_file.parent.mkdir(parents=True, exist_ok=True)
        stale_file.write_text("stale-token\n", encoding="utf-8")

        assert mgr.ensure_token(cfg, initialized=True) is None
        assert not stale_file.exists()

    def test_ttl_clamped_to_minimum_60_seconds(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 1000.0
        monkeypatch.setattr(bootstrap_token_mod.time, "monotonic", lambda: now)

        mgr = BootstrapTokenManager()
        cfg = AppSettings(
            deployment_profile="vps",
            jwt_private_key_path=str(tmp_path / "cfg" / "jwt.pem"),
            bootstrap_token_ttl_seconds=5,
        )
        token = mgr.ensure_token(cfg, initialized=False)
        assert token is not None

        now = 1059.0
        assert mgr.verify(token, settings=cfg, initialized=False) == (True, None)

        now = 1060.0
        assert mgr.verify(token, settings=cfg, initialized=False) == (
            False,
            "EXPIRED_BOOTSTRAP_TOKEN",
        )
        assert not (tmp_path / "cfg" / ".bootstrap_token").exists()


class TestBootstrapTokenApiIntegration:
    @pytest.mark.asyncio
    async def test_vps_fresh_bootstrap_requires_valid_token_and_preserves_token_on_validation_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        key_path = tmp_path / "vps_cfg" / "jwt_private_key.pem"
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.setenv("ONX_PANEL_BIND_HOST", "0.0.0.0")
        monkeypatch.setenv("ONX_JWT_PRIVATE_KEY_PATH", str(key_path))
        monkeypatch.delenv("ONX_BOOTSTRAP_TOKEN", raising=False)

        async with open_test_client(client_addr=("198.51.100.10", 51234)) as client:
            status_res = await client.get("/api/v1/setup/status")
            assert status_res.status_code == 200
            status = status_res.json()
            assert status["initialized"] is False
            assert status["bootstrap_token_required"] is True

            token_file = tmp_path / "vps_cfg" / ".bootstrap_token"
            assert token_file.exists()
            token = token_file.read_text(encoding="utf-8").strip()
            assert len(token) >= 24

            # Missing token -> 403
            missing = await client.post(
                "/api/v1/setup/bootstrap",
                json={"username": "owner", "password": "StrongPassword123!"},
            )
            assert missing.status_code == 403
            assert "server logs" in missing.json()["detail"].lower()

            # Wrong token -> 403
            wrong = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "owner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": "not-the-right-token",
                },
            )
            assert wrong.status_code == 403

            # Valid token + invalid password (too short) -> 422 and token NOT burned
            short_pw = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "owner",
                    "password": "short",
                    "bootstrap_token": token,
                },
            )
            assert short_pw.status_code == 422
            assert token_file.exists()

            # Valid token + invalid username (command failure) -> 422 and token NOT burned
            bad_user = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "bad user name!",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert bad_user.status_code == 422
            assert token_file.exists()

            # Valid token + valid credentials -> 201, GLOBAL default, token consumed & file deleted
            ok = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "vpsowner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert ok.status_code == 201
            assert ok.json()["initialized"] is True
            assert ok.json()["requires_login"] is True
            assert "access_token" not in ok.json()
            assert "refresh_token" not in ok.json()
            assert not ok.headers.get_list("set-cookie")
            assert not token_file.exists()

            after = (await client.get("/api/v1/setup/status")).json()
            assert after["initialized"] is True
            assert after["access_mode"] == "GLOBAL"
            assert after["bootstrap_token_required"] is False

            # Subsequent bootstrap returns 409 Conflict (already initialized)
            again = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "attacker",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert again.status_code == 409

    @pytest.mark.asyncio
    async def test_vps_expired_token_returns_403_with_restart_hint_and_does_not_regenerate(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = 5000.0
        monkeypatch.setattr(bootstrap_token_mod.time, "monotonic", lambda: now)
        key_path = tmp_path / "exp_cfg" / "jwt_private_key.pem"
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.setenv("ONX_JWT_PRIVATE_KEY_PATH", str(key_path))
        monkeypatch.setenv("ONX_BOOTSTRAP_TOKEN_TTL_SECONDS", "60")
        monkeypatch.delenv("ONX_BOOTSTRAP_TOKEN", raising=False)

        async with open_test_client() as client:
            assert (await client.get("/api/v1/setup/status")).json()[
                "bootstrap_token_required"
            ] is True
            token_file = tmp_path / "exp_cfg" / ".bootstrap_token"
            token = token_file.read_text(encoding="utf-8").strip()

            # Advance clock past TTL
            now = 5061.0
            expired_res = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "vpsowner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert expired_res.status_code == 403
            detail = expired_res.json()["detail"]
            assert "expired" in detail.lower()
            assert "restart onx manager" in detail.lower()
            assert not token_file.exists()

            # Subsequent status check must NOT regenerate a new token file without restart
            status_after = (await client.get("/api/v1/setup/status")).json()
            assert status_after["bootstrap_token_required"] is True
            assert not token_file.exists()

            second_attempt = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "vpsowner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert second_attempt.status_code == 403
            assert "expired" in second_attempt.json()["detail"].lower()

    @pytest.mark.asyncio
    async def test_env_override_token_works_and_is_single_use(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
        monkeypatch.setenv("ONX_BOOTSTRAP_TOKEN", "custom-preset-token-xyz")

        async with open_test_client() as client:
            status = (await client.get("/api/v1/setup/status")).json()
            assert status["bootstrap_token_required"] is True

            token_file = resolve_bootstrap_token_path()
            assert token_file.exists()
            assert token_file.read_text(encoding="utf-8").strip() == "custom-preset-token-xyz"

            ok = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "envowner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": "custom-preset-token-xyz",
                },
            )
            assert ok.status_code == 201
            assert not token_file.exists()

            # Verify in-memory state was cleared
            assert bootstrap_token_manager._token is None

    @pytest.mark.asyncio
    async def test_local_loopback_profile_does_not_require_bootstrap_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.delenv("ONX_PANEL_BIND_HOST", raising=False)
        monkeypatch.delenv("MCS_PANEL_BIND_HOST", raising=False)
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)

        async with open_test_client(client_addr=("127.0.0.1", 50001)) as client:
            # Bootstrap succeeds without any bootstrap_token
            boot = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "localowner",
                    "password": "StrongPassword123!",
                },
            )
            assert boot.status_code == 201
            assert boot.json()["initialized"] is True
            assert boot.json()["requires_login"] is True
            assert "access_token" not in boot.json()
            assert "refresh_token" not in boot.json()
            assert not boot.headers.get_list("set-cookie")

            status = (await client.get("/api/v1/setup/status")).json()
            assert status["initialized"] is True
            assert status["access_mode"] == "LOCAL"
            assert status["bootstrap_token_required"] is False

    @pytest.mark.asyncio
    async def test_local_profile_on_non_loopback_requires_bootstrap_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "local")
        monkeypatch.setenv("ONX_PANEL_BIND_HOST", "0.0.0.0")
        monkeypatch.setattr(config_mod, "_ACTIVE_PANEL_BIND_HOST", None)
        monkeypatch.delenv("ONX_BOOTSTRAP_TOKEN", raising=False)

        async with open_test_client() as client:
            status = (await client.get("/api/v1/setup/status")).json()
            assert status["initialized"] is False
            assert status["bootstrap_token_required"] is True

            denied = await client.post(
                "/api/v1/setup/bootstrap",
                json={"username": "lanowner", "password": "StrongPassword123!"},
            )
            assert denied.status_code == 403

            token = resolve_bootstrap_token_path().read_text(encoding="utf-8").strip()
            ok = await client.post(
                "/api/v1/setup/bootstrap",
                json={
                    "username": "lanowner",
                    "password": "StrongPassword123!",
                    "bootstrap_token": token,
                },
            )
            assert ok.status_code == 201
