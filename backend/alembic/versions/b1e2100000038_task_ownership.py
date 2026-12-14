"""Own scheduled work by scope and retain explicit server-deletion archives.

Revision ID: b1e2100000038
Revises: b1e2100000037
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "b1e2100000038"
down_revision: str | None = "b1e2100000037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ARCHIVES = ("server_data_templates", "class_c_snapshots")
_FK_NAMES = {"fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s"}
_TASK_INDEXES = {
    "ix_task_queue_ready": ["status", "delay_until", "created_at"],
    "ix_task_queue_schedule": ["schedule_id", "status"],
    "ix_task_queue_server": ["server_id", "status"],
    "ix_task_queue_retention": ["status", "completed_at"],
}


def _backfill_owner(table_name: str, key_name: str, task_name: str) -> None:
    bind = op.get_bind()
    table = sa.table(
        table_name,
        sa.column(key_name),
        sa.column(task_name),
        sa.column("params_json"),
        sa.column("server_id"),
        sa.column("backup_tier"),
    )
    key = table.c[key_name]
    cursor = ""
    while True:
        rows = bind.execute(
            sa.select(key, table.c.params_json)
            .where(table.c[task_name] == "run_backup_task", key > cursor)
            .order_by(key)
            .limit(500)
        ).all()
        if not rows:
            return
        for row_id, payload in rows:
            try:
                params = json.loads(payload)
            except (ValueError, TypeError):
                continue
            if not isinstance(params, dict):
                continue
            server_id = params.get("server_id")
            tier = params.get("tier", "tier_1")
            if not isinstance(server_id, str) or not server_id.strip() or len(server_id) > 36:
                continue
            if tier not in ("tier_1", "tier_2"):
                continue
            bind.execute(
                table.update().where(key == row_id).values(server_id=server_id, backup_tier=tier)
            )
        cursor = rows[-1][0]


def upgrade() -> None:
    op.add_column("cron_jobs", sa.Column("last_success_at", sa.DateTime(timezone=True)))
    for name in ("cron_jobs", "task_queue"):
        op.add_column(name, sa.Column("server_id", sa.String(36)))
        op.add_column(name, sa.Column("backup_tier", sa.String(16)))
    op.add_column("task_queue", sa.Column("schedule_id", sa.String(36)))
    op.add_column(
        "task_queue",
        sa.Column("claim_generation", sa.Integer(), nullable=False, server_default="0"),
    )
    # Backfill ownership metadata only. Local stale schedules remain for an
    # authorized operator; do not synthesize jobs, activate them, or delete rows.
    _backfill_owner("cron_jobs", "id", "task_name")
    _backfill_owner("task_queue", "task_id", "name")
    op.create_index("ix_cron_jobs_server_id", "cron_jobs", ["server_id"])
    for index_name, columns in _TASK_INDEXES.items():
        op.create_index(index_name, "task_queue", columns)

    inspector = sa.inspect(op.get_bind())
    for name in _ARCHIVES:
        fk = next(
            fk for fk in inspector.get_foreign_keys(name) if fk["referred_table"] == "servers"
        )
        with op.batch_alter_table(name, naming_convention=_FK_NAMES) as table:
            table.drop_constraint(fk["name"] or f"fk_{name}_server_id_servers", type_="foreignkey")
            table.add_column(sa.Column("archived_at", sa.DateTime(timezone=True)))

    op.create_table(
        "server_world_inventories",
        sa.Column(
            "server_id",
            sa.String(36),
            sa.ForeignKey("servers.id", ondelete="CASCADE"),
            primary_key=True,
            nullable=False,
        ),
        sa.Column("inventory", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("server_world_inventories")
    bind = op.get_bind()
    for name in _ARCHIVES:
        table = sa.table(name, sa.column("server_id"))
        servers = sa.table("servers", sa.column("id"))
        if (
            bind.scalar(
                sa.select(table.c.server_id)
                .where(~sa.select(servers.c.id).where(servers.c.id == table.c.server_id).exists())
                .limit(1)
            )
            is not None
        ):
            raise RuntimeError(f"Cannot restore cascading ownership while {name} contains archives")
    for name in _ARCHIVES:
        with op.batch_alter_table(name) as table:
            table.drop_column("archived_at")
            table.create_foreign_key(
                f"fk_{name}_server_id_servers", "servers", ["server_id"], ["id"], ondelete="CASCADE"
            )
    op.drop_index("ix_cron_jobs_server_id", table_name="cron_jobs")
    for index_name in _TASK_INDEXES:
        op.drop_index(index_name, table_name="task_queue")
    with op.batch_alter_table("cron_jobs") as table:
        for column in ("backup_tier", "server_id", "last_success_at"):
            table.drop_column(column)
    with op.batch_alter_table("task_queue") as table:
        for column in ("claim_generation", "schedule_id", "backup_tier", "server_id"):
            table.drop_column(column)
