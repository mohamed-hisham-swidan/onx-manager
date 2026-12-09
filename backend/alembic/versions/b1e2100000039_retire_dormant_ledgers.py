"""Retire dormant ledger tables without discarding data.

Revision ID: b1e2100000039
Revises: b1e2100000038
"""

import sqlalchemy as sa

from alembic import context, op

revision = "b1e2100000039"
down_revision = "b1e2100000038"
branch_labels = None
depends_on = None

_RETIRED_TABLES = (
    "feature_flag_overrides",
    "feature_flags",
    "circuit_breaker_states",
    "saga_steps",
    "saga_instances",
    "dead_letter_events",
    "event_store",
)


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("Apply this revision online; retired tables must be checked for rows.")
    connection = op.get_bind()
    for name in _RETIRED_TABLES:
        if connection.scalar(sa.select(1).select_from(sa.table(name)).limit(1)) is not None:
            raise RuntimeError(
                f"Cannot retire {name}: table is not empty. Export and explicitly dispose of "
                "its rows before retrying."
            )

    for name in _RETIRED_TABLES:
        op.drop_table(name)


def downgrade() -> None:
    # Restore schema only. Upgrade permits dropping only empty tables.
    op.create_table(
        "feature_flags",
        sa.Column("key", sa.String(128), primary_key=True),
        sa.Column("enabled", sa.Boolean(), default=False, nullable=False),
        sa.Column("percentage", sa.Integer(), default=0, nullable=False),
        sa.Column("description", sa.Text(), default="", nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "circuit_breaker_states",
        sa.Column("name", sa.String(128), primary_key=True),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("failure_count", sa.Integer(), default=0, nullable=False),
        sa.Column("last_failure_time", sa.Float(), default=0.0, nullable=False),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "saga_instances",
        sa.Column("saga_id", sa.String(36), primary_key=True),
        sa.Column("saga_type", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("current_step", sa.Integer(), default=0, nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("started_at", sa.Float(), default=0.0, nullable=False),
        sa.Column("timeout_seconds", sa.Float(), default=300.0, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "saga_steps",
        sa.Column("id", sa.Integer(), autoincrement=True, primary_key=True),
        sa.Column(
            "saga_id",
            sa.String(36),
            sa.ForeignKey("saga_instances.saga_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("step_index", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
    )

    op.create_table(
        "event_store",
        sa.UniqueConstraint("previous_hash", name="uq_event_store_previous_hash"),
        sa.Column("previous_hash", sa.String(64), nullable=True),
        sa.Column("hash", sa.String(64), nullable=False, server_default=""),
        sa.Column("id", sa.Integer(), autoincrement=True, primary_key=True),
        sa.Column("event_id", sa.String(36), nullable=False, unique=True),
        sa.Column("event_type", sa.String(128), nullable=False),
        sa.Column("correlation_id", sa.String(36), default="", nullable=False),
        sa.Column("data_json", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), default=1, nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "dead_letter_events",
        sa.Column("replay_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_replay_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("resolved", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("id", sa.Integer(), autoincrement=True, primary_key=True),
        sa.Column("event_id", sa.String(36), nullable=False),
        sa.Column("event_type", sa.String(128), nullable=False),
        sa.Column("data_json", sa.Text(), nullable=False),
        sa.Column("error", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )

    op.create_table(
        "feature_flag_overrides",
        sa.Column("id", sa.Integer(), autoincrement=True, primary_key=True),
        sa.Column(
            "flag_key",
            sa.String(128),
            sa.ForeignKey("feature_flags.key", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(128), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
    )
