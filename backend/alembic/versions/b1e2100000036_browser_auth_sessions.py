"""Browser auth sessions, refresh token lineage, and audit retention anchor.

Revision ID: b1e2100000036
Revises: b1e2100000035
Create Date: 2026-12-08 09:35:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b1e2100000036"
down_revision: str | None = "b1e2100000035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns(table_name: str) -> set[str]:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(table_name):
        return set()
    return {col["name"] for col in inspector.get_columns(table_name)}


def _existing_indexes(table_name: str) -> set[str]:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(table_name):
        return set()
    return {idx["name"] for idx in inspector.get_indexes(table_name) if idx.get("name")}


def _existing_fks(table_name: str) -> set[str]:
    conn = op.get_bind()
    inspector = sa.inspect(conn)
    if not inspector.has_table(table_name):
        return set()
    return {fk["name"] for fk in inspector.get_foreign_keys(table_name) if fk.get("name")}


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    if not inspector.has_table("auth_sessions"):
        op.create_table(
            "auth_sessions",
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "user_id",
                sa.String(length=36),
                sa.ForeignKey("users.id", name="fk_auth_sessions_user_id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "remember_me",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
            sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("idle_expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("absolute_expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("device_label", sa.String(length=255), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
        )
        op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])

    refresh_cols = _existing_columns("refresh_tokens")
    if refresh_cols:
        refresh_indexes = _existing_indexes("refresh_tokens")
        refresh_fks = _existing_fks("refresh_tokens")
        with op.batch_alter_table("refresh_tokens") as batch_op:
            if "session_id" not in refresh_cols:
                batch_op.add_column(sa.Column("session_id", sa.String(length=36), nullable=True))
            if "consumed_at" not in refresh_cols:
                batch_op.add_column(
                    sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True)
                )
            if "replaces_token_id" not in refresh_cols:
                batch_op.add_column(sa.Column("replaces_token_id", sa.Integer(), nullable=True))
            if "fk_refresh_tokens_session_id" not in refresh_fks:
                batch_op.create_foreign_key(
                    "fk_refresh_tokens_session_id",
                    "auth_sessions",
                    ["session_id"],
                    ["id"],
                    ondelete="CASCADE",
                )
            if "fk_refresh_tokens_replaces_token_id" not in refresh_fks:
                batch_op.create_foreign_key(
                    "fk_refresh_tokens_replaces_token_id",
                    "refresh_tokens",
                    ["replaces_token_id"],
                    ["id"],
                    ondelete="SET NULL",
                )
            if "ix_refresh_tokens_session_id" not in refresh_indexes:
                batch_op.create_index("ix_refresh_tokens_session_id", ["session_id"])
            if "ix_refresh_tokens_replaces_token_id" not in refresh_indexes:
                batch_op.create_index("ix_refresh_tokens_replaces_token_id", ["replaces_token_id"])

    if not inspector.has_table("audit_retention_anchor"):
        op.create_table(
            "audit_retention_anchor",
            sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
            sa.Column("last_pruned_audit_id", sa.Integer(), nullable=False),
            sa.Column("last_pruned_hash", sa.String(length=64), nullable=False),
            sa.Column("last_pruned_timestamp", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "pruned_row_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.CheckConstraint("id = 1", name="ck_audit_retention_anchor_singleton"),
        )


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    if inspector.has_table("audit_retention_anchor"):
        op.drop_table("audit_retention_anchor")

    refresh_cols = _existing_columns("refresh_tokens")
    if refresh_cols:
        # Remove session-bound refresh tokens before dropping session/consumption
        # columns so downgrading never exposes browser-session or consumed tokens
        # as usable legacy credentials.
        if "session_id" in refresh_cols:
            op.execute(sa.text("DELETE FROM refresh_tokens WHERE session_id IS NOT NULL"))

        refresh_indexes = _existing_indexes("refresh_tokens")
        refresh_fks = _existing_fks("refresh_tokens")
        with op.batch_alter_table("refresh_tokens") as batch_op:
            if "ix_refresh_tokens_replaces_token_id" in refresh_indexes:
                batch_op.drop_index("ix_refresh_tokens_replaces_token_id")
            if "ix_refresh_tokens_session_id" in refresh_indexes:
                batch_op.drop_index("ix_refresh_tokens_session_id")
            if "fk_refresh_tokens_replaces_token_id" in refresh_fks:
                batch_op.drop_constraint("fk_refresh_tokens_replaces_token_id", type_="foreignkey")
            if "fk_refresh_tokens_session_id" in refresh_fks:
                batch_op.drop_constraint("fk_refresh_tokens_session_id", type_="foreignkey")
            if "replaces_token_id" in refresh_cols:
                batch_op.drop_column("replaces_token_id")
            if "consumed_at" in refresh_cols:
                batch_op.drop_column("consumed_at")
            if "session_id" in refresh_cols:
                batch_op.drop_column("session_id")

    if inspector.has_table("auth_sessions"):
        session_indexes = _existing_indexes("auth_sessions")
        if "ix_auth_sessions_user_id" in session_indexes:
            op.drop_index("ix_auth_sessions_user_id", table_name="auth_sessions")
        op.drop_table("auth_sessions")
