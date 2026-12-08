"""Persist the Local capability requirement and authority epoch.

Revision ID: b1e2100000037
Revises: b1e2100000036
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b1e2100000037"
down_revision: str | None = "b1e2100000036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "system_state",
        sa.Column(
            "require_local_capability", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column(
        "system_state",
        sa.Column(
            "local_authority_epoch", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("system_state") as table:
        table.drop_column("local_authority_epoch")
        table.drop_column("require_local_capability")
