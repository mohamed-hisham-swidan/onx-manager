from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.core.version import get_app_version


class SystemStatusResponse(BaseModel):
    initialized: bool
    access_mode: str
    user_count: int
    version: str = get_app_version()
    advanced_mode_enabled: bool = False
    deployment_profile: Literal["local", "vps"] = "vps"
    password_configured: bool = False
    auth_mode: Literal["local_zero_login", "jwt"] = "jwt"
    bootstrap_token_required: bool = False
    require_local_capability: bool = False


class LocalCapabilityPolicy(BaseModel):
    require_local_capability: bool


class BootstrapRequest(BaseModel):
    username: str | None = None
    email: str | None = None
    password: str = Field(min_length=8)
    display_name: str | None = None
    access_mode: str | None = Field(
        default=None,
        description=(
            "LOCAL or GLOBAL (defaults to GLOBAL on VPS/non-loopback, LOCAL on local loopback)"
        ),
    )
    bootstrap_token: str | None = Field(default=None)

    @model_validator(mode="after")
    def validate_identifier(self) -> BootstrapRequest:
        if not (self.username or self.email or "").strip():
            raise ValueError("username is required")
        return self


class ConfigureCredentialsRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8)
    display_name: str | None = Field(default=None, max_length=128)
    email: str | None = None


class UpdateAccessModeRequest(BaseModel):
    access_mode: str = Field(description="LOCAL or GLOBAL")


class BootstrapResponse(BaseModel):
    success: bool = True
    message: str
    initialized: bool = True
    user_id: str
    username: str
    display_name: str
    access_mode: str
    password_configured: bool = True
    requires_login: bool = True


class ConfigureCredentialsResponse(BaseModel):
    success: bool = True
    message: str
    initialized: bool = True
    user_id: str
    username: str
    display_name: str
    password_configured: bool = True
    requires_login: bool = True
    revoked_sessions: int = 0
