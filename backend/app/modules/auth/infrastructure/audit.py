from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Integer,
    String,
    Text,
    delete,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.persistence.base import Base, TimestampMixin

GENESIS_HASH = "0" * 64
_PG_AUDIT_LOCK_KEY = 0x4F4E584155444954  # "ONXAUDIT"


class AuditLogModel(Base):
    __tablename__ = "audit_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    timestamp = Column(DateTime(timezone=True), nullable=False)
    actor_type = Column(String(32), nullable=False)
    actor_id = Column(String(255), nullable=False)
    action = Column(String(128), nullable=False)
    resource_type = Column(String(128), nullable=False)
    resource_id = Column(String(255), nullable=False)
    old_value = Column(Text, nullable=True)
    new_value = Column(Text, nullable=True)
    ip_address = Column(String(64), nullable=True)
    user_agent = Column(String(512), nullable=True)
    outcome = Column(String(32), nullable=False)
    correlation_id = Column(String(64), nullable=False)
    previous_hash = Column(String(64), nullable=False, unique=True)
    hash = Column(String(64), nullable=False, unique=True)


class AuditRetentionAnchorModel(Base, TimestampMixin):
    __tablename__ = "audit_retention_anchor"

    id = Column(Integer, primary_key=True, default=1)
    last_pruned_audit_id = Column(Integer, nullable=False)
    last_pruned_hash = Column(String(64), nullable=False)
    last_pruned_timestamp = Column(DateTime(timezone=True), nullable=True)
    pruned_row_count = Column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint("id = 1", name="ck_audit_retention_anchor_singleton"),
    )


def _fmt_ts(ts: Any) -> str:
    if isinstance(ts, datetime):
        return ts.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if isinstance(ts, str):
        ts = ts.strip().replace(" ", "T")
        if "+" in ts:
            ts = ts.split("+")[0]
        if not ts.endswith("Z"):
            ts += "Z"
        return ts
    return str(ts)


def _parse_utc_ts(ts: Any) -> datetime | None:
    if isinstance(ts, datetime):
        return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    if isinstance(ts, str):
        cleaned = ts.strip().replace(" ", "T")
        if cleaned.endswith("Z"):
            cleaned = cleaned[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(cleaned)
        except ValueError:
            return None
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    return None


def _is_valid_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdefABCDEF" for ch in value)
    )


def _build_hash_input(data: dict) -> bytes:
    return json.dumps(data, sort_keys=True, default=str).encode()


class AuditLogger:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    def _dialect_name(self) -> str:
        try:
            bind = self._session.get_bind()
            return (bind.dialect.name if bind is not None else "").lower()
        except Exception:
            return ""

    async def _acquire_write_lock(self) -> None:
        """Serialize audit append/prune operations within the active DB transaction."""
        dialect = self._dialect_name()
        if dialect == "postgresql":
            await self._session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_key)"),
                {"lock_key": _PG_AUDIT_LOCK_KEY},
            )
        elif dialect == "sqlite":
            # A harmless write statement on the main DB acquires SQLite's RESERVED write lock
            # before any read snapshot is established, without touching the singleton id=1 row.
            await self._session.execute(
                text("DELETE FROM audit_retention_anchor WHERE id = -1")
            )

    async def _get_anchor(self) -> AuditRetentionAnchorModel | None:
        result = await self._session.execute(
            select(AuditRetentionAnchorModel)
            .where(AuditRetentionAnchorModel.id == 1)
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def log(
        self,
        action: str,
        actor_type: str,
        actor_id: str,
        resource_type: str,
        resource_id: str,
        outcome: str,
        correlation_id: str = "",
        old_value: str | None = None,
        new_value: str | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        max_retries: int = 5,
    ) -> None:
        cid = correlation_id or uuid.uuid4().hex
        if self._dialect_name() == "postgresql":
            await self._acquire_write_lock()

        for attempt in range(max_retries):
            previous_hash = await self._get_latest_hash()
            timestamp = datetime.now(UTC)

            row_data = {
                "timestamp": _fmt_ts(timestamp),
                "actor_type": actor_type,
                "actor_id": actor_id,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "old_value": old_value,
                "new_value": new_value,
                "ip_address": ip_address,
                "user_agent": user_agent,
                "outcome": outcome,
                "correlation_id": cid,
                "previous_hash": previous_hash,
            }
            current_hash = hashlib.sha256(_build_hash_input(row_data)).hexdigest()

            entry = AuditLogModel(
                timestamp=timestamp,
                actor_type=actor_type,
                actor_id=actor_id,
                action=action,
                resource_type=resource_type,
                resource_id=resource_id,
                old_value=old_value,
                new_value=new_value,
                ip_address=ip_address,
                user_agent=user_agent,
                outcome=outcome,
                correlation_id=cid,
                previous_hash=previous_hash,
                hash=current_hash,
            )

            try:
                if hasattr(self._session, "begin_nested"):
                    async with self._session.begin_nested():
                        self._session.add(entry)
                        await self._session.flush()
                else:
                    self._session.add(entry)
                    await self._session.flush()
                return
            except IntegrityError:
                if attempt == max_retries - 1:
                    raise RuntimeError(
                        f"AuditLogger.log failed after {max_retries} attempts "
                        "due to concurrent append conflicts"
                    ) from None
                await asyncio.sleep(0.01 * (attempt + 1))

        raise RuntimeError("AuditLogger.log retry loop exhausted")

    async def verify_chain(self, from_id: int = 0, to_id: int = 0) -> dict:
        anchor = await self._get_anchor()
        stmt = text("SELECT * FROM audit_log ORDER BY id ASC")
        result = await self._session.execute(stmt)
        rows = result.fetchall()

        errors: list[dict] = []
        if anchor is not None and (
            anchor.last_pruned_audit_id is None
            or int(anchor.last_pruned_audit_id) < 1
            or anchor.pruned_row_count is None
            or int(anchor.pruned_row_count) < 1
            or not _is_valid_sha256_hex(anchor.last_pruned_hash)
            or anchor.last_pruned_hash == GENESIS_HASH
        ):
            errors.append(
                {
                    "id": 0,
                    "error": "invalid_retention_anchor",
                    "last_pruned_audit_id": anchor.last_pruned_audit_id,
                    "pruned_row_count": anchor.pruned_row_count,
                }
            )

        if not rows:
            if anchor is not None:
                errors.append({"id": 0, "error": "missing_retained_audit_chain"})
            return {
                "valid": len(errors) == 0,
                "checked": 0,
                "errors": errors,
                "anchored": anchor is not None,
                "anchor_last_pruned_id": anchor.last_pruned_audit_id if anchor else None,
            }

        first_row = dict(rows[0]._mapping)
        first_id = int(first_row.get("id", 0))
        if anchor is not None:
            if first_id <= int(anchor.last_pruned_audit_id):
                errors.append(
                    {
                        "id": first_id,
                        "error": "anchor_overlap",
                        "expected_after_id": int(anchor.last_pruned_audit_id),
                        "got": first_id,
                    }
                )
            previous_hash = str(anchor.last_pruned_hash or "")
        else:
            previous_hash = GENESIS_HASH
            if first_row.get("previous_hash", "") != GENESIS_HASH:
                errors.append(
                    {
                        "id": first_id,
                        "error": "missing_retention_anchor",
                        "expected": GENESIS_HASH,
                        "got": first_row.get("previous_hash", ""),
                    }
                )

        checked = 0
        prev_id: int | None = None

        for row in rows:
            row_dict = dict(row._mapping)
            row_id = int(row_dict.get("id", 0))
            stored_hash = row_dict.get("hash", "")

            if prev_id is not None and row_id <= prev_id:
                errors.append(
                    {
                        "id": row_id,
                        "error": "non_monotonic_id",
                        "previous_id": prev_id,
                        "got": row_id,
                    }
                )

            row_data = {
                "timestamp": _fmt_ts(row_dict.get("timestamp", "")),
                "actor_type": row_dict.get("actor_type", ""),
                "actor_id": row_dict.get("actor_id", ""),
                "action": row_dict.get("action", ""),
                "resource_type": row_dict.get("resource_type", ""),
                "resource_id": row_dict.get("resource_id", ""),
                "old_value": row_dict.get("old_value"),
                "new_value": row_dict.get("new_value"),
                "ip_address": row_dict.get("ip_address"),
                "user_agent": row_dict.get("user_agent"),
                "outcome": row_dict.get("outcome", ""),
                "correlation_id": row_dict.get("correlation_id", ""),
                "previous_hash": previous_hash,
            }
            computed = hashlib.sha256(_build_hash_input(row_data)).hexdigest()

            if row_dict.get("previous_hash", "") != previous_hash:
                errors.append(
                    {
                        "id": row_id,
                        "error": "previous_hash_mismatch",
                        "expected": previous_hash,
                        "got": row_dict.get("previous_hash", ""),
                    }
                )

            if computed != stored_hash:
                errors.append(
                    {
                        "id": row_id,
                        "error": "hash_mismatch",
                        "expected": computed,
                        "got": stored_hash,
                    }
                )

            previous_hash = stored_hash
            prev_id = row_id

            if (from_id <= 0 or row_id >= from_id) and (to_id <= 0 or row_id <= to_id):
                checked += 1

            if to_id > 0 and row_id >= to_id:
                break

        return {
            "valid": len(errors) == 0,
            "checked": checked,
            "errors": errors,
            "anchored": anchor is not None,
            "anchor_last_pruned_id": anchor.last_pruned_audit_id if anchor else None,
        }

    async def prune_older_than(self, cutoff: datetime) -> int:
        """Verify chain & anchor, checkpoint contiguous prefix older than cutoff, then prune.

        Always retains the newest chain row so SQLite integer PKs never reuse previously
        pruned IDs and the retained head remains linked to the durable retention anchor.
        Caller owns transaction commit/rollback.
        """
        cutoff_utc = cutoff.replace(tzinfo=UTC) if cutoff.tzinfo is None else cutoff.astimezone(UTC)

        # Acquire writer lock BEFORE taking any read snapshot of audit_log / anchor.
        await self._acquire_write_lock()

        # Fail closed: never prune or bless an existing broken chain.
        pre_check = await self.verify_chain()
        if not pre_check["valid"]:
            raise RuntimeError(
                f"Audit chain verification failed prior to retention prune "
                f"({len(pre_check['errors'])} error(s))"
            )

        rows = (
            await self._session.execute(
                select(
                    AuditLogModel.id,
                    AuditLogModel.timestamp,
                    AuditLogModel.previous_hash,
                    AuditLogModel.hash,
                ).order_by(AuditLogModel.id.asc())
            )
        ).all()

        # Retain at least the latest row so monotonic IDs are never reused on SQLite.
        if len(rows) <= 1:
            return 0

        # Identify strictly contiguous ID prefix older than cutoff (never sparse delete).
        prefix_rows: list[Any] = []
        for row in rows[:-1]:
            row_ts = _parse_utc_ts(row.timestamp)
            if row_ts is None or row_ts >= cutoff_utc:
                break
            prefix_rows.append(row)

        if not prefix_rows:
            return 0

        last_pruned = prefix_rows[-1]
        first_retained = rows[len(prefix_rows)]
        if (
            int(first_retained.id) <= int(last_pruned.id)
            or str(first_retained.previous_hash) != str(last_pruned.hash)
        ):
            raise RuntimeError("Audit chain linkage invalid at retention boundary")

        last_pruned_ts = _parse_utc_ts(last_pruned.timestamp)
        anchor = await self._get_anchor()
        if anchor is None:
            anchor = AuditRetentionAnchorModel(
                id=1,
                last_pruned_audit_id=int(last_pruned.id),
                last_pruned_hash=str(last_pruned.hash),
                last_pruned_timestamp=last_pruned_ts,
                pruned_row_count=len(prefix_rows),
            )
            self._session.add(anchor)
        else:
            if int(last_pruned.id) <= int(anchor.last_pruned_audit_id):
                raise RuntimeError("Audit retention anchor would move backwards")
            anchor.last_pruned_audit_id = int(last_pruned.id)
            anchor.last_pruned_hash = str(last_pruned.hash)
            anchor.last_pruned_timestamp = last_pruned_ts
            anchor.pruned_row_count = int(anchor.pruned_row_count or 0) + len(prefix_rows)

        # Upsert durable checkpoint BEFORE deleting any audit_log rows.
        await self._session.flush()

        del_result = await self._session.execute(
            delete(AuditLogModel).where(AuditLogModel.id <= int(last_pruned.id))
        )
        deleted_count = (
            int(del_result.rowcount)
            if del_result.rowcount is not None and del_result.rowcount >= 0
            else len(prefix_rows)
        )

        # Verify retained first link and anchor integrity after DELETE.
        post_check = await self.verify_chain()
        if not post_check["valid"]:
            raise RuntimeError(
                f"Post-prune audit chain verification failed "
                f"({len(post_check['errors'])} error(s))"
            )

        return deleted_count

    async def _get_latest_hash(self) -> str:
        stmt = text("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
        result = await self._session.execute(stmt)
        row = result.fetchone()
        if row is not None:
            return row[0]

        anchor = await self._get_anchor()
        if anchor is not None and _is_valid_sha256_hex(anchor.last_pruned_hash):
            return str(anchor.last_pruned_hash)
        return GENESIS_HASH
