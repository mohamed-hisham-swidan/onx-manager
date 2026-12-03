"""Time-limited one-time bootstrap token for securing first-run VPS setup."""

from __future__ import annotations

import contextlib
import hmac
import logging
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path

from app.core.config import AppSettings, ConfigFactory
from app.core.local_auth import is_local_profile_and_loopback_bound, is_loopback_bind_host

logger = logging.getLogger(__name__)

DEFAULT_BOOTSTRAP_TOKEN_TTL_SECONDS = 1800
MIN_BOOTSTRAP_TOKEN_TTL_SECONDS = 60
BOOTSTRAP_TOKEN_FILENAME = ".bootstrap_token"
_DEFAULT_CONFIG_DIR = Path("config")


def resolve_bootstrap_token_path(settings: AppSettings | None = None) -> Path:
    """Resolve ``<config_dir>/.bootstrap_token`` alongside ``jwt_private_key_path``."""
    cfg = settings or ConfigFactory.global_settings()
    if cfg.jwt_private_key_path:
        return Path(cfg.jwt_private_key_path).parent / BOOTSTRAP_TOKEN_FILENAME
    return _DEFAULT_CONFIG_DIR / BOOTSTRAP_TOKEN_FILENAME


def _resolve_ttl_seconds(settings: AppSettings) -> int:
    raw_value: int | str | None = None
    if "bootstrap_token_ttl_seconds" in getattr(settings, "model_fields_set", set()):
        raw_value = settings.bootstrap_token_ttl_seconds
    else:
        env_val = os.environ.get("ONX_BOOTSTRAP_TOKEN_TTL_SECONDS")
        if env_val is not None and env_val.strip():
            raw_value = env_val.strip()
        else:
            raw_value = settings.bootstrap_token_ttl_seconds

    try:
        parsed = int(raw_value)
    except (TypeError, ValueError):
        parsed = DEFAULT_BOOTSTRAP_TOKEN_TTL_SECONDS
    return max(MIN_BOOTSTRAP_TOKEN_TTL_SECONDS, parsed)


def _resolve_configured_token(settings: AppSettings) -> str:
    if "bootstrap_token" in getattr(settings, "model_fields_set", set()):
        explicit = (settings.bootstrap_token or "").strip()
        if explicit:
            return explicit
    env_token = os.environ.get("ONX_BOOTSTRAP_TOKEN", "").strip()
    if env_token:
        return env_token
    return (settings.bootstrap_token or "").strip()


def _write_token_file_atomic(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path_str = tempfile.mkstemp(
        prefix=".bootstrap_token_",
        suffix=".tmp",
        dir=path.parent,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"{token}\n")
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path_str, 0o600)
        os.replace(tmp_path_str, path)
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(path, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp_path_str):
                os.unlink(tmp_path_str)
        raise


def _unlink_safely(path: Path | None) -> None:
    if path is None:
        return
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


class BootstrapTokenManager:
    """Manages a process-scoped, time-limited, single-use first-run setup token."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: float | None = None
        self._expired: bool = False
        self._token_path: Path | None = None

    def is_required(self, settings: AppSettings | None, initialized: bool) -> bool:
        """Return True when first-run bootstrap must be authorized with a setup token."""
        if initialized:
            return False
        cfg = settings or ConfigFactory.global_settings()
        if not is_local_profile_and_loopback_bound(cfg):
            return True
        return not is_loopback_bind_host(cfg.panel_bind_host)

    def ensure_token(self, settings: AppSettings | None, initialized: bool) -> str | None:
        """Ensure an active setup token exists when required, or clean up once initialized."""
        cfg = settings or ConfigFactory.global_settings()
        token_path = resolve_bootstrap_token_path(cfg)

        with self._lock:
            if initialized:
                self._clear_locked(extra_path=token_path)
                return None

            if not self.is_required(cfg, initialized=False):
                return None

            if self._expired:
                _unlink_safely(self._token_path)
                _unlink_safely(token_path)
                return None

            if self._token is not None:
                if self._expires_at is not None and time.monotonic() >= self._expires_at:
                    self._mark_expired_locked(extra_path=token_path)
                    return None
                return self._token

            configured = _resolve_configured_token(cfg)
            token = configured or secrets.token_urlsafe(24)
            ttl_seconds = _resolve_ttl_seconds(cfg)

            self._token = token
            self._expires_at = time.monotonic() + ttl_seconds
            self._expired = False
            self._token_path = token_path

            try:
                _write_token_file_atomic(token_path, token)
            except OSError:
                logger.warning(
                    "Unable to persist one-time setup token file to %s; "
                    "token remains active in memory",
                    token_path,
                    exc_info=True,
                )

            ttl_minutes = max(1, round(ttl_seconds / 60))
            logger.warning(
                "\n"
                "========================================================================\n"
                "  ONX MANAGER FIRST-TIME SETUP TOKEN (valid for %d minutes)\n"
                "  Token: %s\n"
                "  Enter this one-time token on the /setup page to create the Owner account.\n"
                "  If expired, restart ONX Manager to generate a fresh setup token.\n"
                "========================================================================",
                ttl_minutes,
                token,
            )
            return token

    def verify(
        self,
        provided_token: str | None,
        *,
        settings: AppSettings | None = None,
        initialized: bool = False,
    ) -> tuple[bool, str | None]:
        """Verify a candidate setup token without consuming it."""
        with self._lock:
            if self._expired:
                _unlink_safely(self._token_path)
                return False, "EXPIRED_BOOTSTRAP_TOKEN"

            if self._token is not None:
                if self._expires_at is not None and time.monotonic() >= self._expires_at:
                    self._mark_expired_locked()
                    return False, "EXPIRED_BOOTSTRAP_TOKEN"

                if not provided_token or not isinstance(provided_token, str):
                    return False, "INVALID_BOOTSTRAP_TOKEN"

                if not hmac.compare_digest(provided_token.strip(), self._token):
                    return False, "INVALID_BOOTSTRAP_TOKEN"

                return True, None

            if not self.is_required(settings, initialized):
                return True, None

            return False, "INVALID_BOOTSTRAP_TOKEN"

    def consume(self) -> None:
        """Invalidate the active setup token and remove the persisted token file."""
        with self._lock:
            self._clear_locked()

    def reset(self, *, unlink_file: bool = False) -> None:
        """Reset manager state (primarily for isolated test runs)."""
        with self._lock:
            if unlink_file:
                _unlink_safely(self._token_path)
            self._token = None
            self._expires_at = None
            self._expired = False
            self._token_path = None

    def _mark_expired_locked(self, *, extra_path: Path | None = None) -> None:
        _unlink_safely(self._token_path)
        if extra_path is not None and extra_path != self._token_path:
            _unlink_safely(extra_path)
        self._token = None
        self._expires_at = None
        self._expired = True
        self._token_path = None

    def _clear_locked(self, *, extra_path: Path | None = None) -> None:
        _unlink_safely(self._token_path)
        if extra_path is not None and extra_path != self._token_path:
            _unlink_safely(extra_path)
        self._token = None
        self._expires_at = None
        self._expired = False
        self._token_path = None


bootstrap_token_manager = BootstrapTokenManager()


def reset_bootstrap_token_manager(*, unlink_file: bool = False) -> None:
    """Reset the module-level bootstrap token singleton (for tests)."""
    bootstrap_token_manager.reset(unlink_file=unlink_file)
