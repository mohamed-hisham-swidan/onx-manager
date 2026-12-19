from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import Field, field_validator
from pydantic_settings import (
    BaseSettings,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
)

from app.core.exceptions import InvalidValueError
from app.core.identity import IDENTITY
from app.core.version import get_app_version
from app.modules.server.domain.value_objects import default_provider_for_platform


class AppSettings(BaseSettings):
    app_name: str = IDENTITY.project_name
    version: str = get_app_version()
    debug: bool = False
    log_level: str = "INFO"
    log_json: bool = True
    database_url: str = f"sqlite+aiosqlite:///data/{IDENTITY.db_filename_new}"
    database_echo: bool = False
    allow_insecure_keys: bool = False
    cors_origins: list[str] = ["*"]
    rate_limit_per_minute: int = 60
    trust_cloudflare_header: bool = False
    idempotency_ttl_hours: int = 24
    circuit_breaker_timeout_seconds: int = 30
    circuit_breaker_max_failures: int = 5
    event_bus_retry_attempts: int = 3
    event_bus_subscriber_timeout: float = 10.0
    saga_timeout_seconds: int = 300
    jwt_private_key: str = Field(default="", repr=False)
    jwt_private_key_path: str = ""
    bootstrap_token: str = Field(default="", repr=False)
    bootstrap_token_ttl_seconds: int = 1800
    servers_data_dir: str = "data/servers"
    backup_encryption_key_path: str = ""
    master_kek_file: str = ""
    master_kek: str = Field(default="", repr=False)
    curseforge_api_key: str = Field(default="", repr=False)
    storage_backend: str = "local"
    backup_storage_path: str = "data/backups"
    plugin_providers: str = "modrinth"
    s3_bucket: str = ""
    s3_region: str = "us-east-1"
    s3_access_key_id: str = Field(default="", repr=False)
    s3_secret_access_key: str = Field(default="", repr=False)
    s3_endpoint_url: str = ""
    s3_prefix: str = ""
    panel_bind_host: str = "127.0.0.1"
    panel_bind_port: int = 8000
    panel_origin: str = ""
    metrics_interval_seconds: float = 5.0
    post_running_grace_seconds: float = 30.0
    import_max_zip_size_mb: int = 1024
    files_max_upload_size_mb: int = 512
    import_staging_dir: str = "data/staging"
    docker_default_image: str = "eclipse-temurin:21-jre-jammy"
    docker_network: str = Field(
        default="bridge",
        description="Docker network attached to managed server containers",
    )
    docker_test_image: str = (
        "itzg/minecraft-server:java25@sha256:dc7913a69c878594ff7b568862b2cd5541fac6e409d1dc86f0313b1ef7a4d9d4"
    )
    host_data_dir: str = ""
    host_state_dir: str = ""
    host_state_host_dir: str = ""
    test_artifact_retention_hours: float = 24.0
    server_startup_timeout_seconds: int = 400
    test_boot_timeout_seconds: int = 400
    advanced_mode_enabled: bool = Field(default_factory=lambda: os.name == "posix")
    deployment_profile: Literal["local", "vps"] = "vps"
    host_ram_reserve_mb: int = 0
    host_cpu_reserve: float = 0.0
    static_dir: str = ""
    allow_legacy_run_sh: bool = False

    model_config = {"env_prefix": "ONX_", "extra": "ignore"}

    @field_validator("deployment_profile", mode="before")
    @classmethod
    def _normalize_deployment_profile(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip().lower()
        return value

    @field_validator("panel_origin", mode="before")
    @classmethod
    def _validate_panel_origin(cls, value: Any) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("panel_origin must be a string")
        if value == "":
            return ""
        from app.core.browser_authority import validate_canonical_origin

        return validate_canonical_origin(value)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,  # noqa: ARG003
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        return (
            init_settings,
            EnvSettingsSource(settings_cls, env_prefix="ONX_"),
            EnvSettingsSource(settings_cls, env_prefix="MCS_"),
            dotenv_settings,
            file_secret_settings,
        )


@dataclass(frozen=True)
class ServerConfig:
    server_id: str
    name: str
    minecraft_version: str = "1.20.4"
    memory_min_mb: int = 1024
    memory_max_mb: int = 2048
    port: int = 25565
    auto_start: bool = False
    auto_restart: bool = True
    backup_enabled: bool = True
    backup_interval_minutes: int = 60
    provider: str = field(default_factory=default_provider_for_platform)
    java_args: list[str] = field(default_factory=lambda: ["-XX:+UseG1GC"])
    env_vars: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "server_id": self.server_id,
            "name": self.name,
            "minecraft_version": self.minecraft_version,
            "memory_min_mb": self.memory_min_mb,
            "memory_max_mb": self.memory_max_mb,
            "port": self.port,
            "auto_start": self.auto_start,
            "auto_restart": self.auto_restart,
            "backup_enabled": self.backup_enabled,
            "backup_interval_minutes": self.backup_interval_minutes,
            "provider": self.provider,
            "java_args": list(self.java_args),
            "env_vars": dict(self.env_vars),
        }


class ConfigFactory:
    @staticmethod
    def global_settings() -> AppSettings:
        return AppSettings()

    @staticmethod
    def for_server(server_id: str, overrides: dict[str, Any] | None = None) -> ServerConfig:
        base = ServerConfig(server_id=server_id, name=server_id)

        config_dir = Path("config") / "servers"
        file_path = config_dir / f"{server_id}.yaml"
        if file_path.exists():
            with open(file_path) as f:
                raw = yaml.safe_load(f) or {}
            base = _merge_config(base, raw)

        env_prefix_legacy = (
            f"{IDENTITY.env_prefix_legacy}SERVER_{server_id.upper().replace('-', '_')}_"
        )
        env_prefix_new = f"{IDENTITY.env_prefix_new}SERVER_{server_id.upper().replace('-', '_')}_"
        env_overrides = _read_env_overrides(env_prefix_legacy)
        env_overrides_new = _read_env_overrides(env_prefix_new)
        if env_overrides or env_overrides_new:
            merged_env = {**env_overrides, **env_overrides_new}
            base = _merge_config(base, merged_env)

        if overrides:
            base = _merge_config(base, overrides)

        return base

    @staticmethod
    def load_file(path: str) -> dict[str, Any]:
        with open(path) as f:
            return yaml.safe_load(f) or {}


def _merge_config(base: ServerConfig, overrides: dict[str, Any]) -> ServerConfig:
    kwargs = {
        "server_id": base.server_id,
        "name": base.name,
        "minecraft_version": base.minecraft_version,
        "memory_min_mb": base.memory_min_mb,
        "memory_max_mb": base.memory_max_mb,
        "port": base.port,
        "auto_start": base.auto_start,
        "auto_restart": base.auto_restart,
        "backup_enabled": base.backup_enabled,
        "backup_interval_minutes": base.backup_interval_minutes,
        "provider": base.provider,
        "java_args": list(base.java_args),
        "env_vars": dict(base.env_vars),
    }
    for key, value in overrides.items():
        if key in kwargs:
            if (key == "java_args" and isinstance(value, list)) or (
                key == "env_vars" and isinstance(value, dict)
            ):
                kwargs[key] = value
            else:
                kwargs[key] = value
    return ServerConfig(**kwargs)


def _read_env_overrides(prefix: str) -> dict[str, Any]:
    overrides: dict[str, Any] = {}
    type_map = {
        "MEMORY_MIN_MB": int,
        "MEMORY_MAX_MB": int,
        "PORT": int,
        "AUTO_START": _to_bool,
        "AUTO_RESTART": _to_bool,
        "BACKUP_ENABLED": _to_bool,
        "BACKUP_INTERVAL_MINUTES": int,
    }
    for key, converter in type_map.items():
        env_key = f"{prefix}{key}"
        value = os.environ.get(env_key)
        if value is not None:
            target_key = key.lower()
            overrides[target_key] = converter(value)
    return overrides


def _to_bool(value: str) -> bool:
    return value.lower() in ("1", "true", "yes")


_ACTIVE_PANEL_BIND_HOST: str | None = None
_ACTIVE_PANEL_BIND_PORT: int | None = None


def init_active_panel_bind(host: str | None = None, port: int | None = None) -> tuple[str, int]:
    """Capture or override the frozen boot-time panel socket bind (Decision 5 / F-72B-06).

    This captures the physical bind address established when the Uvicorn TCP server
    socket is bound at process launch. It remains frozen for the entire lifetime of
    the process and is NOT affected by dynamic mutations to settings.yaml / LiveSettings.
    """
    global _ACTIVE_PANEL_BIND_HOST, _ACTIVE_PANEL_BIND_PORT
    if host is not None and port is not None:
        _ACTIVE_PANEL_BIND_HOST = host
        _ACTIVE_PANEL_BIND_PORT = port
    else:
        h, p = get_panel_bind()
        _ACTIVE_PANEL_BIND_HOST = host if host is not None else h
        _ACTIVE_PANEL_BIND_PORT = port if port is not None else p
    return _ACTIVE_PANEL_BIND_HOST, _ACTIVE_PANEL_BIND_PORT


def get_active_panel_bind() -> tuple[str, int]:
    """Return the frozen boot-time panel socket bind address.

    Initializes once from ``get_panel_bind()`` on first access if not explicitly
    initialized during application lifespan.
    """
    global _ACTIVE_PANEL_BIND_HOST, _ACTIVE_PANEL_BIND_PORT
    if _ACTIVE_PANEL_BIND_HOST is None or _ACTIVE_PANEL_BIND_PORT is None:
        init_active_panel_bind()
    assert _ACTIVE_PANEL_BIND_HOST is not None
    assert _ACTIVE_PANEL_BIND_PORT is not None
    return _ACTIVE_PANEL_BIND_HOST, _ACTIVE_PANEL_BIND_PORT


def get_panel_bind() -> tuple[str, int]:
    """Single authoritative reader for the Panel bind address (Decision 3).

    Explicit precedence (highest to lowest):
      1. Environment variables: ``ONX_PANEL_BIND_HOST`` / ``MCS_PANEL_BIND_HOST``
         (and ``ONX_PANEL_BIND_PORT`` / ``MCS_PANEL_BIND_PORT``).
      2. Live persisted settings: ``config/settings.yaml`` (``panel_bind_host``).
      3. Default ``AppSettings`` (``127.0.0.1:8000``).

    All Cloudflare ingress computation and panel-bind consumers must read the
    bind from this accessor — never from uvicorn CLI literals or scattered
    ``:8000`` strings.
    """
    settings = ConfigFactory.global_settings()
    if "MCS_PANEL_BIND_HOST" in os.environ or "ONX_PANEL_BIND_HOST" in os.environ:
        host = settings.panel_bind_host
    else:
        from app.core.settings_store import get_live_settings

        live = get_live_settings()
        host = live.panel_bind_host or settings.panel_bind_host
    return host, settings.panel_bind_port


def _is_ipv4_loopback(host: str) -> bool:
    import ipaddress

    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.version == 4 and addr.is_loopback


def panel_ingress_target() -> str:
    """Compute the Cloudflare ingress service target from the panel bind.

    The ingress MUST target a loopback/local address. ``0.0.0.0`` (and any
    non-loopback host) is rejected as a tunnel ingress target.
    """
    host, port = get_panel_bind()
    host = host.strip().lower()
    if host in ("0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0", ""):
        raise InvalidValueError(
            "panel_bind_host",
            host,
            "0.0.0.0 is not a valid tunnel ingress target; must be loopback (127.0.0.0/8 or ::1)",
        )
    if host in ("localhost", "::1"):
        host = "127.0.0.1"
    if not _is_ipv4_loopback(host):
        raise InvalidValueError(
            "panel_bind_host",
            host,
            "must resolve to loopback (127.0.0.0/8 or ::1) for Cloudflare ingress",
        )
    return f"http://{host}:{port}"


def local_panel_ingress_target() -> str:
    """Resolve local loopback HTTP URL for panel-local tunnel processes.

    Even when the panel listens on a wildcard address (``0.0.0.0`` or ``::``),
    local tunnel agents on the same host (``cloudflared`` / ``playit``) reach it
    safely via ``http://127.0.0.1:<port>`` without requiring a panel restart.
    Non-wildcard, non-loopback custom IPs still raise ``InvalidValueError``.
    """
    host, port = get_panel_bind()
    normalized = host.strip().lower()
    if normalized in ("0.0.0.0", "::", "::0", "0:0:0:0:0:0:0:0", "", "localhost", "::1"):
        return f"http://127.0.0.1:{port}"
    if _is_ipv4_loopback(normalized):
        return f"http://{normalized}:{port}"
    raise InvalidValueError(
        "panel_bind_host",
        normalized,
        "must resolve to loopback or wildcard bind for local tunnel ingress",
    )
