"""Durable browser authentication session store and atomic refresh rotation.

Framework-independent SQLAlchemy async service. Functions never commit; the
caller owns transaction boundaries (including committing reuse denials that
persist family revocation and audit events before returning).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import case, exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AuthenticationError
from app.core.security import hash_api_key
from app.modules.auth.infrastructure.jwt import create_refresh_token, verify_access_token
from app.modules.auth.infrastructure.models import (
    AuthSessionModel,
    RefreshTokenModel,
    UserModel,
)

DEFAULT_IDLE_TTL = timedelta(hours=12)
DEFAULT_ABSOLUTE_TTL = timedelta(hours=24)
REMEMBER_IDLE_TTL = timedelta(days=14)
REMEMBER_ABSOLUTE_TTL = timedelta(days=30)
DEVICE_LABEL_MAX_LENGTH = 255


class RotationOutcome(StrEnum):
    ROTATED = "rotated"
    REUSE = "reuse"
    DENIED = "denied"


@dataclass(frozen=True)
class RotationResult:
    outcome: RotationOutcome
    session: AuthSessionModel | None = None
    next_raw_token: str | None = None
    session_id: str | None = None
    user_id: str | None = None


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _idle_ttl(remember_me: bool) -> timedelta:
    return REMEMBER_IDLE_TTL if remember_me else DEFAULT_IDLE_TTL


def _absolute_ttl(remember_me: bool) -> timedelta:
    return REMEMBER_ABSOLUTE_TTL if remember_me else DEFAULT_ABSOLUTE_TTL


def device_name(user_agent: str | None) -> str | None:
    """Store only recognized display names, never arbitrary header text."""
    ua = (user_agent or "")[:1024].lower()
    clients = (
        ("electron/", "ONX Desktop"), ("onx-manager/", "ONX Desktop"),
        ("edg/", "Edge"), ("edga/", "Edge"), ("edgios/", "Edge"),
        ("opr/", "Opera"), ("firefox/", "Firefox"), ("fxios/", "Firefox"),
        ("chrome/", "Chrome"), ("crios/", "Chrome"), ("safari/", "Safari"),
    )
    systems = (
        ("android", "Android"), ("iphone", "iOS"), ("ipad", "iPadOS"),
        ("windows", "Windows"), ("cros ", "ChromeOS"), ("mac os", "macOS"),
        ("linux", "Linux"),
    )
    client = next((name for marker, name in clients if marker in ua), None)
    system = next((name for marker, name in systems if marker in ua), None)
    return " · ".join(filter(None, (client, system))) or None


def _normalize_device_label(device_label: str | None) -> str | None:
    if device_label is None:
        return None
    cleaned = device_label.strip()
    if not cleaned:
        return None
    return cleaned[:DEVICE_LABEL_MAX_LENGTH]


async def issue_session(
    db: AsyncSession,
    user_id: str,
    *,
    remember_me: bool,
    device_label: str | None,
    now: datetime,
) -> tuple[AuthSessionModel, str]:
    """Create a durable browser session and its initial refresh token.

    Returns ``(session, raw_refresh_token)`` for the internal HTTP caller only.
    Only the SHA-256 digest is persisted. Caller owns ``commit()``.
    """
    now_utc = _ensure_utc(now)
    idle_expires_at = now_utc + _idle_ttl(remember_me)
    absolute_expires_at = now_utc + _absolute_ttl(remember_me)

    session_id = str(uuid.uuid4())
    auth_session = AuthSessionModel(
        id=session_id,
        user_id=user_id,
        remember_me=remember_me,
        last_activity_at=now_utc,
        idle_expires_at=idle_expires_at,
        absolute_expires_at=absolute_expires_at,
        revoked_at=None,
        device_label=_normalize_device_label(device_label),
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(auth_session)
    await db.flush()

    raw_token = create_refresh_token()
    refresh_token = RefreshTokenModel(
        user_id=user_id,
        session_id=session_id,
        token_hash=hash_api_key(raw_token),
        expires_at=absolute_expires_at,
        is_revoked=False,
        revoked_at=None,
        consumed_at=None,
        replaces_token_id=None,
        created_at=now_utc,
        updated_at=now_utc,
    )
    db.add(refresh_token)
    await db.flush()

    return auth_session, raw_token


async def rotate_session(
    db: AsyncSession,
    raw_token: str,
    *,
    now: datetime,
) -> RotationResult:
    """Atomically rotate a browser session refresh token with reuse detection.

    Executes a conditional UPDATE first (no prior SELECT snapshot, no process
    lock, no SELECT FOR UPDATE). Does not extend ``idle_expires_at``.
    On confirmed reuse before the family's absolute expiration, revokes the
    entire session family and returns ``RotationOutcome.REUSE`` with safe
    ``session_id`` and ``user_id`` so the caller can record audit events and
    durably commit the revocation before returning an error response.
    """
    if not raw_token:
        return RotationResult(outcome=RotationOutcome.DENIED)

    now_utc = _ensure_utc(now)
    token_hash = hash_api_key(raw_token)

    active_session_and_user_exists = exists(
        select(1)
        .select_from(AuthSessionModel)
        .join(UserModel, UserModel.id == AuthSessionModel.user_id)
        .where(
            AuthSessionModel.id == RefreshTokenModel.session_id,
            AuthSessionModel.user_id == RefreshTokenModel.user_id,
            AuthSessionModel.revoked_at.is_(None),
            AuthSessionModel.idle_expires_at > now_utc,
            AuthSessionModel.absolute_expires_at > now_utc,
            UserModel.is_active.is_(True),
        )
    )

    claim_stmt = (
        update(RefreshTokenModel)
        .where(
            RefreshTokenModel.token_hash == token_hash,
            RefreshTokenModel.session_id.is_not(None),
            RefreshTokenModel.consumed_at.is_(None),
            RefreshTokenModel.is_revoked.is_(False),
            RefreshTokenModel.revoked_at.is_(None),
            RefreshTokenModel.expires_at > now_utc,
            active_session_and_user_exists,
        )
        .values(
            consumed_at=now_utc,
            updated_at=now_utc,
        )
        .execution_options(synchronize_session=False)
    )
    claim_result = await db.execute(claim_stmt)

    if (claim_result.rowcount or 0) == 1:
        winner_stmt = (
            select(RefreshTokenModel.id, AuthSessionModel)
            .join(AuthSessionModel, AuthSessionModel.id == RefreshTokenModel.session_id)
            .where(RefreshTokenModel.token_hash == token_hash)
        )
        winner_row = (await db.execute(winner_stmt)).one()
        consumed_token_id: int = winner_row[0]
        auth_session: AuthSessionModel = winner_row[1]

        next_raw_token = create_refresh_token()
        successor = RefreshTokenModel(
            user_id=auth_session.user_id,
            session_id=auth_session.id,
            token_hash=hash_api_key(next_raw_token),
            expires_at=_ensure_utc(auth_session.absolute_expires_at),
            is_revoked=False,
            revoked_at=None,
            consumed_at=None,
            replaces_token_id=consumed_token_id,
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(successor)
        await db.flush()

        return RotationResult(
            outcome=RotationOutcome.ROTATED,
            session=auth_session,
            next_raw_token=next_raw_token,
            session_id=auth_session.id,
            user_id=auth_session.user_id,
        )

    miss_stmt = (
        select(
            RefreshTokenModel.session_id,
            RefreshTokenModel.user_id,
            RefreshTokenModel.consumed_at,
            AuthSessionModel.absolute_expires_at,
        )
        .join(AuthSessionModel, AuthSessionModel.id == RefreshTokenModel.session_id)
        .where(
            RefreshTokenModel.token_hash == token_hash,
            RefreshTokenModel.session_id.is_not(None),
        )
    )
    miss_row = (await db.execute(miss_stmt)).one_or_none()
    if miss_row is None or miss_row.consumed_at is None:
        return RotationResult(outcome=RotationOutcome.DENIED)

    if _ensure_utc(miss_row.absolute_expires_at) <= now_utc:
        return RotationResult(outcome=RotationOutcome.DENIED)

    family_session_id: str = miss_row.session_id
    family_user_id: str = miss_row.user_id

    await db.execute(
        update(AuthSessionModel)
        .where(
            AuthSessionModel.id == family_session_id,
            AuthSessionModel.revoked_at.is_(None),
        )
        .values(
            revoked_at=now_utc,
            updated_at=now_utc,
        )
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(RefreshTokenModel)
        .where(
            RefreshTokenModel.session_id == family_session_id,
            RefreshTokenModel.is_revoked.is_(False),
        )
        .values(
            is_revoked=True,
            revoked_at=now_utc,
            updated_at=now_utc,
        )
        .execution_options(synchronize_session=False)
    )

    return RotationResult(
        outcome=RotationOutcome.REUSE,
        session_id=family_session_id,
        user_id=family_user_id,
    )


async def load_active_session(
    db: AsyncSession,
    session_id: str,
    *,
    now: datetime,
) -> AuthSessionModel | None:
    """Load an active, unrevoked, unexpired session owned by an active user."""
    now_utc = _ensure_utc(now)
    stmt = (
        select(AuthSessionModel)
        .join(UserModel, UserModel.id == AuthSessionModel.user_id)
        .where(
            AuthSessionModel.id == session_id,
            UserModel.is_active.is_(True),
            AuthSessionModel.revoked_at.is_(None),
            AuthSessionModel.idle_expires_at > now_utc,
            AuthSessionModel.absolute_expires_at > now_utc,
        )
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def touch_session(
    db: AsyncSession,
    session_id: str,
    *,
    now: datetime,
) -> bool:
    """Monotonically extend a live session's activity and idle deadline.

    Clamps ``idle_expires_at`` to ``absolute_expires_at`` and never moves
    ``last_activity_at`` or ``idle_expires_at`` backwards under concurrent
    requests. Returns ``True`` if a live session was updated.
    """
    now_utc = _ensure_utc(now)
    default_candidate_idle = now_utc + DEFAULT_IDLE_TTL
    remember_candidate_idle = now_utc + REMEMBER_IDLE_TTL

    candidate_idle = case(
        (AuthSessionModel.remember_me.is_(True), remember_candidate_idle),
        else_=default_candidate_idle,
    )
    clamped_idle = case(
        (candidate_idle < AuthSessionModel.absolute_expires_at, candidate_idle),
        else_=AuthSessionModel.absolute_expires_at,
    )
    monotonic_idle = case(
        (clamped_idle > AuthSessionModel.idle_expires_at, clamped_idle),
        else_=AuthSessionModel.idle_expires_at,
    )
    monotonic_last_activity = case(
        (AuthSessionModel.last_activity_at < now_utc, now_utc),
        else_=AuthSessionModel.last_activity_at,
    )
    active_user_exists = exists(
        select(1).where(
            UserModel.id == AuthSessionModel.user_id,
            UserModel.is_active.is_(True),
        )
    )

    stmt = (
        update(AuthSessionModel)
        .where(
            AuthSessionModel.id == session_id,
            AuthSessionModel.revoked_at.is_(None),
            AuthSessionModel.idle_expires_at > now_utc,
            AuthSessionModel.absolute_expires_at > now_utc,
            active_user_exists,
        )
        .values(
            last_activity_at=monotonic_last_activity,
            idle_expires_at=monotonic_idle,
            updated_at=now_utc,
        )
        .execution_options(synchronize_session=False)
    )
    result = await db.execute(stmt)
    return (result.rowcount or 0) == 1


async def list_sessions(
    db: AsyncSession,
    user_id: str,
    *,
    now: datetime,
) -> list[AuthSessionModel]:
    """List active sessions for an active user without exposing token hashes."""
    now_utc = _ensure_utc(now)
    stmt = (
        select(AuthSessionModel)
        .join(UserModel, UserModel.id == AuthSessionModel.user_id)
        .where(
            AuthSessionModel.user_id == user_id,
            UserModel.is_active.is_(True),
            AuthSessionModel.revoked_at.is_(None),
            AuthSessionModel.idle_expires_at > now_utc,
            AuthSessionModel.absolute_expires_at > now_utc,
        )
        .order_by(
            AuthSessionModel.last_activity_at.desc(),
            AuthSessionModel.created_at.desc(),
            AuthSessionModel.id.asc(),
        )
    )
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def resolve_session_from_cookies(
    db: AsyncSession,
    *,
    access_token: str = "",
    refresh_token: str = "",
) -> tuple[str, str] | None:
    """Resolve ``(session_id, user_id)`` from presented browser auth cookies.

    Checks the refresh cookie first (including consumed/rotated tokens), then
    falls back to a cryptographically verified RS256 access cookie (allowing
    expired ``exp``) matched against ``auth_sessions``. Never trusts unverified
    caller input.
    """
    if refresh_token:
        token_hash = hash_api_key(refresh_token)
        stmt = select(
            RefreshTokenModel.session_id,
            RefreshTokenModel.user_id,
        ).where(
            RefreshTokenModel.token_hash == token_hash,
            RefreshTokenModel.session_id.is_not(None),
        )
        row = (await db.execute(stmt)).one_or_none()
        if row is not None and row.session_id and row.user_id:
            return str(row.session_id), str(row.user_id)

    if access_token:
        try:
            claims = verify_access_token(access_token, allow_expired=True)
            cand_sid = str(claims.get("sid") or "").strip()
            cand_sub = str(claims.get("sub") or "").strip()
            if cand_sid and cand_sub:
                sess_row = (
                    await db.execute(
                        select(AuthSessionModel.id, AuthSessionModel.user_id).where(
                            AuthSessionModel.id == cand_sid,
                            AuthSessionModel.user_id == cand_sub,
                        )
                    )
                ).one_or_none()
                if sess_row is not None:
                    return str(sess_row.id), str(sess_row.user_id)
        except AuthenticationError:
            pass

    return None


async def revoke_sessions(
    db: AsyncSession,
    user_id: str,
    *,
    now: datetime,
    only_session_id: str | None = None,
    except_session_id: str | None = None,
) -> tuple[str, ...]:
    """Revoke matching active/unrevoked sessions for a user and their pending tokens.

    Returns the affected stable session IDs for downstream socket invalidation.
    """
    now_utc = _ensure_utc(now)
    conditions = [
        AuthSessionModel.user_id == user_id,
        AuthSessionModel.revoked_at.is_(None),
    ]
    if only_session_id is not None:
        conditions.append(AuthSessionModel.id == only_session_id)
    if except_session_id is not None:
        conditions.append(AuthSessionModel.id != except_session_id)

    revoke_stmt = (
        update(AuthSessionModel)
        .where(*conditions)
        .values(
            revoked_at=now_utc,
            updated_at=now_utc,
        )
        .returning(AuthSessionModel.id)
        .execution_options(synchronize_session=False)
    )
    affected_ids = tuple((await db.execute(revoke_stmt)).scalars().all())

    if affected_ids:
        await db.execute(
            update(RefreshTokenModel)
            .where(
                RefreshTokenModel.session_id.in_(affected_ids),
                RefreshTokenModel.is_revoked.is_(False),
            )
            .values(
                is_revoked=True,
                revoked_at=now_utc,
                updated_at=now_utc,
            )
            .execution_options(synchronize_session=False)
        )

    return affected_ids
