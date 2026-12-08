from datetime import datetime

from pydantic import BaseModel, Field, model_validator

from app.api.v1.schemas.common import BaseResponse


class LoginRequest(BaseModel):
    username: str | None = None
    email: str | None = None
    password: str = Field(min_length=1)
    remember_me: bool = False
    device_label: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def validate_identifier(self) -> "LoginRequest":
        if not (self.username or self.email or "").strip():
            raise ValueError("username is required")
        return self


class LoginResponse(BaseResponse):
    authenticated: bool = True
    session_id: str
    user_id: str
    username: str
    display_name: str
    remember_me: bool
    expires_in: int = 900
    idle_expires_at: datetime
    absolute_expires_at: datetime


class RefreshResponse(BaseResponse):
    authenticated: bool = True
    session_id: str
    remember_me: bool
    expires_in: int = 900
    idle_expires_at: datetime
    absolute_expires_at: datetime


class LogoutResponse(BaseResponse):
    authenticated: bool = False
    logged_out: bool = True


class SessionItemResponse(BaseResponse):
    session_id: str
    current: bool
    remember_me: bool
    device_label: str | None = None
    created_at: datetime
    last_activity_at: datetime
    idle_expires_at: datetime
    absolute_expires_at: datetime


class RevokeOtherSessionsResponse(BaseResponse):
    revoked_count: int


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=128)
    permissions: list[str] = Field(default_factory=list)
    expires_at: datetime | None = None


class ApiKeyResponse(BaseResponse):
    api_key_id: str
    name: str
    prefix: str
    key: str | None = None
    permissions: list[str]
    expires_at: datetime | None = None
    is_revoked: bool
    created_at: datetime
