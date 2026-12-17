from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import ValidationError as PydanticValidationError

from app.core.exceptions import (
    AuthenticationError,
    ConflictError,
    InfrastructureError,
    InternalError,
    InvalidValueError,
    MCSError,
    NotFoundError,
    PermissionDenied,
    RateLimitExceeded,
    ValidationError,
)

logger = logging.getLogger(__name__)

_SENSITIVE_KEY_TOKENS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "secret",
        "token",
        "bootstrap_token",
        "refresh_token",
        "access_token",
        "api_key",
        "apikey",
        "key",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "private_key",
        "passphrase",
    }
)

_FORBIDDEN_VALIDATION_DETAIL_KEYS: frozenset[str] = frozenset(
    {"body", "input", "ctx", "raw", "value"}
)

_SAFE_PYDANTIC_MESSAGES: dict[str, str] = {
    "missing": "Field required",
    "string_too_short": "Value is too short",
    "string_too_long": "Value is too long",
    "string_type": "Input should be a valid string",
    "string_pattern_mismatch": "Value does not match expected format",
    "int_parsing": "Input should be a valid integer",
    "int_type": "Input should be a valid integer",
    "bool_parsing": "Input should be a valid boolean",
    "bool_type": "Input should be a valid boolean",
    "datetime_parsing": "Input should be a valid datetime",
    "datetime_from_date_parsing": "Input should be a valid datetime",
    "list_type": "Input should be a valid list",
    "dict_type": "Input should be a valid object",
    "json_invalid": "Invalid JSON payload",
    "value_error": "Invalid value",
    "extra_forbidden": "Extra inputs are not permitted",
}


def _is_sensitive_name(name: str) -> bool:
    lowered = name.strip().lower()
    if not lowered:
        return False
    if lowered in _SENSITIVE_KEY_TOKENS:
        return True
    return any(
        tok in lowered
        for tok in (
            "password", "secret", "token", "api_key", "apikey", "credential", "cookie", "auth"
        )
    )


def _is_sensitive_loc(loc: Sequence[Any]) -> bool:
    return any(_is_sensitive_name(str(part)) for part in loc)


def _sanitize_value(value: Any, *, depth: int = 0) -> Any:
    if depth > 6:
        return "[truncated]"
    if isinstance(value, Mapping):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            k_str = str(k)
            k_low = k_str.lower()
            if k_str == "needs_reauth" and type(v) is bool:
                sanitized[k_str] = v
                continue
            if k_low in _FORBIDDEN_VALIDATION_DETAIL_KEYS or _is_sensitive_name(k_str):
                continue
            sanitized[k_str] = _sanitize_value(v, depth=depth + 1)
        return sanitized
    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item, depth=depth + 1) for item in value]
    return value


def _sanitize_details(details: Any) -> Any:
    if details is None:
        return None
    if isinstance(details, Mapping):
        cleaned = _sanitize_value(details)
        return cleaned if cleaned else None
    return _sanitize_value(details)


def _safe_request_path(request: Request | None) -> str:
    """Return ONLY the URL path, never query parameters or fragments."""
    if request is None:
        return ""
    return request.url.path


def _request_id(request: Request | None) -> str:
    if request is None:
        return ""
    return getattr(request.state, "request_id", "") or request.headers.get("X-Request-ID", "")


def build_redacted_auth_audit_payload(
    *,
    event_type: str,
    outcome: str,
    reason_code: str = "",
    target_field: str | None = None,
    path: str = "",
    request_id: str = "",
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a typed, strictly redacted audit payload for credential/invite events.

    Never includes request bodies, query strings, raw tokens, passwords, or keys.
    """
    safe_path = path.split("?", 1)[0].split("#", 1)[0] if path else ""
    payload: dict[str, Any] = {
        "event_type": event_type,
        "outcome": outcome,
    }
    if reason_code:
        payload["reason_code"] = reason_code
    if target_field:
        payload["target_field"] = str(target_field)
    if safe_path:
        payload["path"] = safe_path
    if request_id:
        payload["request_id"] = request_id
    if metadata:
        safe_meta = _sanitize_value(metadata)
        if safe_meta:
            payload["metadata"] = safe_meta
    return payload


async def record_redacted_auth_audit(
    session: Any,
    *,
    action: str,
    actor_type: str,
    actor_id: str,
    resource_type: str,
    resource_id: str,
    outcome: str,
    reason_code: str = "",
    target_field: str | None = None,
    request: Request | None = None,
    ip_address: str | None = None,
    user_agent: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> None:
    """Persist a typed, redacted credential/invite audit record without exposing secrets."""
    from app.modules.auth.infrastructure.audit import AuditLogger

    req_id = _request_id(request)
    payload = build_redacted_auth_audit_payload(
        event_type=action,
        outcome=outcome,
        reason_code=reason_code,
        target_field=target_field,
        path=_safe_request_path(request),
        request_id=req_id,
        metadata=metadata,
    )
    audit = AuditLogger(session)
    await audit.log(
        action=action,
        actor_type=actor_type,
        actor_id=actor_id or "anonymous",
        resource_type=resource_type,
        resource_id=resource_id or "unknown",
        outcome=outcome,
        correlation_id=req_id,
        new_value=json.dumps(payload, sort_keys=True),
        ip_address=ip_address,
        user_agent=user_agent,
    )


_ERROR_STATUS_MAP: dict[str, int] = {
    "NOT_FOUND": 404,
    "SERVER_NOT_RUNNING": 404,
    "OPERATION_NOT_FOUND": 404,
    "CONFLICT": 409,
    "CLAIM_ACTIVE": 409,
    "DUPLICATE_TARGET": 409,
    "PORT_ALREADY_REGISTERED": 409,
    "OPERATION_CONCURRENCY_CONFLICT": 409,
    "SERVER_BUSY": 409,
    "PORT_OCCUPIED": 409,
    "SERVER_STOP_FAILED": 409,
    "SERVER_STOP_UNCONFIRMED": 409,
    "RESTART_STOP_FAILED": 409,
    "DELETE_STOP_NOT_CONFIRMED": 409,
    "DELETE_PROVISIONING_ACTIVE": 409,
    "DELETE_ARTIFACT_DISPOSITION_REQUIRED": 409,
    "DELETE_ARTIFACTS_BUSY": 409,
    "DELETE_ARTIFACTS_PINNED": 409,
    "DELETE_ARTIFACT_CLEANUP_PENDING": 409,
    "EXPOSURE_TEARDOWN_PENDING": 409,
    "UNSUPPORTED_PROXY_RUNTIME": 422,
    "RESTORE_SERVER_ACTIVE": 409,
    "OPERATION_ALREADY_TERMINAL": 409,
    "INVALID_STATE_TRANSITION": 409,
    "SERVER_MODE_VERSIONING_DISABLED": 409,
    "DUPLICATE_PORT_SET": 409,
    "PORT_ALLOCATION_EXHAUSTED": 409,
    "HOT_CLONE_REFUSED": 409,
    "BRANCH_RUNTIME_ACTIVE": 409,
    "BRANCH_CONCURRENCY_LIMIT": 409,
    "BOT_RUN_INSUFFICIENT_RESOURCES": 422,
    "INSUFFICIENT_HOST_RESOURCES": 409,
    "GIT_REPOSITORY_STATE": 409,
    "DIRTY_WORKTREE": 409,
    "MERGE_CONFLICT": 409,
    "ENVIRONMENT_CHOICE_REQUIRED": 409,
    "BRANCH_MOVED": 409,
    "LIVE_SYNC_CONFLICT": 409,
    "LIVE_SYNC_FAILED": 502,
    "GIT_REF_INVALID": 422,
    "GIT_REMOTE_URL_INVALID": 422,
    "GIT_TRACKED_FILE_TOO_LARGE": 413,
    "SECRET_FILE_IN_GIT_FORBIDDEN": 422,
    "CASE_COLLISION": 422,
    "GIT_CONFIGURATION_ERROR": 500,
    "GIT_UNSUPPORTED_PLATFORM": 501,
    "GIT_NOT_INSTALLED": 422,
    "GIT_UNAVAILABLE": 503,
    "GIT_TIMEOUT": 504,
    "MASTER_KEK_MISSING": 503,
    "MASTER_KEK_INVALID": 503,
    "MASTER_KEK_VERSION_MISMATCH": 409,
    "SECURITY_PERMISSION_ERROR": 503,
    "CAS_UNSUPPORTED_PLATFORM": 501,
    "BACKUP_PINNED": 409,
    "INSUFFICIENT_STORAGE": 507,
    "FENCING_TOKEN_MISMATCH": 409,
    "REFRESH_RECOVERY_REQUIRED": 409,
    "REPO_LEASE_TIMEOUT": 409,
    "UNSUPPORTED_FORGE_VERSION": 422,
    "CURSEFORGE_API_KEY_MISSING": 409,
    "HOSTILE_EXECUTABLE_REJECTED": 422,
    "UNTRUSTED_DOWNLOAD_HOST": 422,
    "MANUAL_DOWNLOAD_REQUIRED": 409,
    "UPGRADE_BLOCKED": 409,
    "LEC_MISSING": 409,
    "HEALTH_GATE_FAILED": 502,
    "MODPACK_FORMAT_INVALID": 422,
    "NO_COMPATIBLE_VERSION": 422,
    "CLIENT_ONLY_MOD": 422,
    "VALIDATION_ERROR": 422,
    "INVALID_PLUGIN_JAR": 422,
    "INVALID_SERVER_STATE": 422,
    "WARNING_NOT_ACKNOWLEDGED": 422,
    "METHOD_PROTOCOL_INCOMPATIBLE": 422,
    "UNREGISTERED_PORT": 422,
    "INVALID_SERVICE_TYPE": 422,
    "AUTHENTICATION_ERROR": 401,
    "PERMISSION_DENIED": 403,
    "PASSWORD_REQUIRED_FOR_EXPOSURE": 403,
    "RATE_LIMIT_EXCEEDED": 429,
    "INFRASTRUCTURE_ERROR": 503,
    "FILESYSTEM_CLEANUP_FAILED": 500,
    "INTERNAL_ERROR": 500,
    "GUARD_CONFIGURATION_ERROR": 500,
    "HANDLER_NOT_FOUND": 500,
    "UNEXPECTED_ERROR": 500,
}


def check_command_result(result: CommandResult) -> dict[str, Any]:  # noqa: F821
    """Raise proper HTTP errors from a CommandResult based on its error_code."""
    if result.success:
        return result.data or result.details or {}
    status = _ERROR_STATUS_MAP.get(result.error_code or "", 400)
    raise MCSError(
        message=result.error or "",
        code=result.error_code or "UNEXPECTED_ERROR",
        details=result.details,
        http_status=status,
    )


def _error_response(
    status: int,
    error: str,
    code: str,
    detail: dict | None = None,
    request: Request | None = None,
    retryable: bool | None = None,
) -> JSONResponse:
    req_id = _request_id(request)
    is_retryable = retryable if retryable is not None else (status in (429, 503, 504))
    safe_error = (error or "").strip() or code.replace("_", " ").title()

    return JSONResponse(
        status_code=status,
        content={
            "code": code,
            "message": safe_error,
            "details": detail,
            "request_id": req_id,
            "retryable": is_retryable,
            # Legacy keys (backward-compatible)
            "error": safe_error,
            "error_code": code,
            "detail": detail if detail is not None else safe_error,
            "timestamp": datetime.now(UTC).isoformat(),
        },
    )


def _safe_validation_errors(raw_errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return strictly non-secret validation error entries (loc, type, msg only)."""
    safe: list[dict[str, Any]] = []
    for err in raw_errors:
        loc = [str(part) for part in (err.get("loc") or ())]
        err_type = str(err.get("type") or "validation_error")
        sensitive = _is_sensitive_loc(loc)

        if sensitive:
            msg = _SAFE_PYDANTIC_MESSAGES.get(err_type, "Invalid value")
        elif err_type in _SAFE_PYDANTIC_MESSAGES:
            if err_type == "value_error":
                # Avoid leaking value-bearing exception wording from custom validators.
                msg = _SAFE_PYDANTIC_MESSAGES["value_error"]
            else:
                msg = _SAFE_PYDANTIC_MESSAGES[err_type]
        else:
            raw_msg = str(err.get("msg") or "Invalid value").strip()
            # Drop any Pydantic "Value error, ..." wrapper that could echo raw values.
            msg = "Invalid value" if raw_msg.lower().startswith("value error") else raw_msg

        safe.append(
            {
                "loc": loc,
                "type": err_type,
                "msg": msg,
            }
        )
    return safe


async def request_validation_error_handler(
    request: Request,
    exc: RequestValidationError | PydanticValidationError,
) -> JSONResponse:
    safe_errors = _safe_validation_errors(exc.errors())
    logger.warning(
        "RequestValidationError: path=%s request_id=%s fields=%s",
        _safe_request_path(request),
        _request_id(request),
        [e["loc"] for e in safe_errors],
    )
    return _error_response(
        status=422,
        error="Request validation failed",
        code="VALIDATION_ERROR",
        detail={"errors": safe_errors},
        request=request,
    )


async def mcs_error_handler(request: Request, exc: MCSError) -> JSONResponse:
    safe_details = _sanitize_details(exc.details)
    safe_message = exc.message
    if isinstance(exc, InvalidValueError) or exc.code == "VALIDATION_ERROR":
        raw_details = exc.details if isinstance(exc.details, Mapping) else {}
        field = str(raw_details.get("field") or "")
        reason = str(raw_details.get("reason") or "").strip()
        if _is_sensitive_name(field):
            safe_message = reason or f"Invalid value for '{field}'"
        elif reason and "value" in raw_details and field:
            safe_message = f"Invalid value for '{field}': {reason}"
    logger.warning(
        "MCSError: code=%s path=%s request_id=%s",
        exc.code,
        _safe_request_path(request),
        _request_id(request),
    )
    return _error_response(
        status=exc.http_status,
        error=safe_message,
        code=exc.code,
        detail=jsonable_encoder(safe_details) if safe_details is not None else None,
        request=request,
    )


async def validation_error_handler(request: Request, exc: ValidationError) -> JSONResponse:
    safe_details = _sanitize_details(exc.details)
    safe_message = exc.message
    if isinstance(exc, InvalidValueError):
        field = str((exc.details or {}).get("field") or "")
        reason = str((exc.details or {}).get("reason") or "").strip()
        if _is_sensitive_name(field):
            safe_message = reason or f"Invalid value for '{field}'"
        elif reason and ":" in safe_message:
            # Preserve semantic reason without unnecessarily echoing raw submitted values
            safe_message = f"Invalid value for '{field}': {reason}" if field else reason
    logger.warning(
        "ValidationError: code=%s field=%s path=%s request_id=%s",
        exc.code,
        (exc.details or {}).get("field") if isinstance(exc.details, Mapping) else None,
        _safe_request_path(request),
        _request_id(request),
    )
    return _error_response(
        status=exc.http_status or 422,
        error=safe_message,
        code=exc.code,
        detail=jsonable_encoder(safe_details) if safe_details is not None else None,
        request=request,
    )


async def authentication_error_handler(request: Request, exc: AuthenticationError) -> JSONResponse:
    return _error_response(status=401, error=exc.message, code=exc.code, request=request)


async def permission_denied_handler(request: Request, exc: PermissionDenied) -> JSONResponse:
    return _error_response(status=403, error=exc.message, code=exc.code, request=request)


async def not_found_handler(request: Request, exc: NotFoundError) -> JSONResponse:
    return _error_response(status=404, error=exc.message, code=exc.code, request=request)


async def conflict_error_handler(request: Request, exc: ConflictError) -> JSONResponse:
    safe_details = _sanitize_details(exc.details)
    return _error_response(
        status=exc.http_status or 409,
        error=exc.message,
        code=exc.code,
        detail=jsonable_encoder(safe_details) if safe_details is not None else None,
        request=request,
    )


async def rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    retry_after = exc.details.get("retry_after", 60) if exc.details else 60
    safe_details = _sanitize_details(exc.details)
    req_id = _request_id(request)
    return JSONResponse(
        status_code=429,
        content={
            "code": exc.code,
            "message": exc.message,
            "details": safe_details,
            "request_id": req_id,
            "retryable": True,
            "error": exc.message,
            "error_code": exc.code,
            "detail": safe_details,
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers={"Retry-After": str(retry_after)},
    )


async def infrastructure_error_handler(request: Request, exc: InfrastructureError) -> JSONResponse:
    logger.error(
        "InfrastructureError: code=%s path=%s request_id=%s",
        exc.code,
        _safe_request_path(request),
        _request_id(request),
    )
    safe_details = _sanitize_details(exc.details)
    return _error_response(
        status=exc.http_status or 503,
        error=exc.message,
        code=exc.code,
        detail=jsonable_encoder(safe_details) if safe_details is not None else None,
        request=request,
        retryable=exc.retryable,
    )


async def internal_error_handler(request: Request, exc: InternalError) -> JSONResponse:
    logger.exception(
        "InternalError: path=%s request_id=%s",
        _safe_request_path(request),
        _request_id(request),
    )
    return _error_response(status=500, error=exc.message, code=exc.code, request=request)


async def unhandled_error_handler(request: Request, _exc: Exception) -> JSONResponse:
    logger.exception(
        "Unhandled exception: path=%s request_id=%s",
        _safe_request_path(request),
        _request_id(request),
    )
    return _error_response(
        status=500,
        error="Internal server error",
        code="INTERNAL_ERROR",
        request=request,
    )


def register_error_handlers(app: FastAPI) -> None:  # noqa: F821
    app.add_exception_handler(RequestValidationError, request_validation_error_handler)
    app.add_exception_handler(PydanticValidationError, request_validation_error_handler)
    app.add_exception_handler(ValidationError, validation_error_handler)
    app.add_exception_handler(AuthenticationError, authentication_error_handler)
    app.add_exception_handler(PermissionDenied, permission_denied_handler)
    app.add_exception_handler(NotFoundError, not_found_handler)
    app.add_exception_handler(ConflictError, conflict_error_handler)
    app.add_exception_handler(RateLimitExceeded, rate_limit_handler)
    app.add_exception_handler(InfrastructureError, infrastructure_error_handler)
    app.add_exception_handler(InternalError, internal_error_handler)
    app.add_exception_handler(MCSError, mcs_error_handler)
    app.add_exception_handler(Exception, unhandled_error_handler)
