"""Database Alembic migrations, revision floor, reconciler, SQLite locking, and stray-DB tests."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sqlite3
import subprocess
import sys
import uuid
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.core.command_bus import (
    Command,
    CommandBus,
    CommandHandler,
    CommandResult,
    DatabaseBusyRetryMiddleware,
)
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.identity import IDENTITY
from app.core.persistence.base import BaseRepository
from app.core.persistence.db import DatabaseEngine, create_async_engine, create_engine, database
from app.core.persistence.db_revision import (
    EXPECTED_ALEMBIC_HEAD,
    RELEASE_MINIMUM_DB_REVISION,
    check_database_compatibility,
    evaluate_revision,
    load_revision_parents,
)
from app.core.persistence.reconciler import (
    DatabaseReconciler,
    ReconcileAction,
    ReconcileLock,
    ReconcileStatus,
    canonicalize_db_url,
    redact_db_url,
)
from app.modules.activity.application.subscriber import ActivityEventSubscriber
from app.modules.activity.infrastructure.repository import SQLActivityRepository
from app.modules.monitoring.infrastructure.collector import MetricsCollector
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application.commands.create_branch import (
    CreateBranchCommand,
    CreateBranchHandler,
)
from app.modules.versioning.application.commands.create_commit import (
    CreateCommitCommand,
    CreateCommitHandler,
)
from app.modules.versioning.infrastructure.repository import SQLVersioningRepository
from tests.helpers import BACKEND_DIR, make_alembic_cfg

_REPO_ROOT = BACKEND_DIR.parent
_ALEMBIC_DIR = BACKEND_DIR / "alembic"


def _sync_inspect(db_path: Path):
    engine = create_engine(f"sqlite:///{db_path.as_posix()}")
    return engine, inspect(engine)


# ── Preserved migration roundtrips (b1e2100000033 & b1e2100000035) ──────────


@pytest.mark.no_isolated_db
def test_migration_b1e2100000033_username_and_password_configured_roundtrip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "mig_33.db"
    cfg = make_alembic_cfg(db_path)

    command.upgrade(cfg, "b1e2100000032")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users "
            "(id, email, password_hash, display_name, is_active, created_at, updated_at) "
            "VALUES ('u-1', 'owner@example.com', 'h1', 'Owner', 1, "
            "'2026-11-22T00:00:00', '2026-11-22T00:00:00')"
        )
        conn.execute(
            "INSERT INTO system_state (id, initialized, access_mode, created_at, updated_at) "
            "VALUES ('default', 0, 'LOCAL', '2026-11-22T00:00:00', '2026-11-22T00:00:00')"
        )
        conn.commit()

    command.upgrade(cfg, "b1e2100000033")
    with sqlite3.connect(db_path) as conn:
        cols = {row[1]: row for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert cols["username"][3] == 1 and cols["email"][3] == 0
        assert "ix_users_username" in {
            row[1] for row in conn.execute("PRAGMA index_list(users)").fetchall()
        }
        assert conn.execute("SELECT username FROM users WHERE id='u-1'").fetchone() == (
            "owner@example.com",
        )
        assert conn.execute(
            "SELECT password_configured FROM system_state WHERE id='default'"
        ).fetchone() == (0,)

        conn.execute(
            "INSERT INTO users (id, username, email, password_hash, display_name, "
            "is_active, created_at, updated_at) VALUES ('u-3', 'alice', NULL, 'h3', 'alice', 1, "
            "'2026-11-22T00:00:00', '2026-11-22T00:00:00')"
        )
        conn.commit()

    command.downgrade(cfg, "b1e2100000032")
    with sqlite3.connect(db_path) as conn:
        cols_down = {row[1]: row for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        assert "username" not in cols_down and cols_down["email"][3] == 1
        assert conn.execute("SELECT email FROM users WHERE id='u-3'").fetchone() == (
            "alice@local.invalid",
        )

    command.upgrade(cfg, "b1e2100000033")


@pytest.mark.no_isolated_db
def test_migration_b1e2100000035_rbac_v2_roundtrip_and_backfill(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_35.db"
    cfg = make_alembic_cfg(db_path)

    command.upgrade(cfg, "b1e2100000034")
    now = "2026-11-26T18:00:00"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO roles (id, name, description, permissions) VALUES (?, ?, ?, ?)",
            ("r-member", "member", "Legacy member", json.dumps(["server:read", "server:create"])),
        )
        conn.execute(
            "INSERT INTO roles (id, name, description, permissions) VALUES (?, ?, ?, ?)",
            ("r-admin", "admin", "Admin", json.dumps(["admin:full"])),
        )
        conn.execute(
            "INSERT INTO users (id, username, email, password_hash, display_name, is_active, "
            "created_at, updated_at) VALUES "
            "('u-sa', 'opuser', 'op@example.com', 'h1', 'Op', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO users (id, username, email, password_hash, display_name, is_active, "
            "created_at, updated_at) VALUES "
            "('u-view', 'viewuser', 'view@example.com', 'h2', 'Viewer', 1, ?, ?)",
            (now, now),
        )
        conn.execute("INSERT INTO user_roles (user_id, role_id) VALUES ('u-sa', 'r-member')")
        conn.execute("INSERT INTO user_roles (user_id, role_id) VALUES ('u-view', 'r-member')")
        conn.execute(
            "INSERT INTO servers (id, name, server_type, minecraft_version, memory_min_mb, "
            "memory_max_mb, java_args, group_id, status, provisioning_retryable, port, motd, "
            "max_players, gamemode, difficulty, spawn_protection, pvp, enable_command_block, "
            "online_mode, whitelist_enabled, view_distance, simulation_distance, mode, provider, "
            "location_type, working_directory, startup_jar, startup_command, primary_world, "
            "uptime_seconds, restart_count, created_at, updated_at) "
            "VALUES ('srv-1', 'Alpha', 'paper', '1.21.1', 1024, 2048, '', 'default', "
            "'created', 0, 25565, 'hi', 20, 'survival', 'easy', 16, 1, 0, 1, 0, 10, 10, "
            "'simple', '', 'local', '.', 'server.jar', '', 'world', 0.0, 0, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO server_memberships (id, server_id, user_id, role, created_at, updated_at) "
            "VALUES ('m-1', 'srv-1', 'u-sa', 'dev', ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO invitations (id, token_hash, token_prefix, creator_id, email, "
            "global_role, server_id, server_role, status, max_uses, use_count, "
            "created_at, updated_at) VALUES ('inv-1', 'thash', 'mcis_a', 'u-sa', NULL, "
            "'member', 'srv-1', 'viewer', 'ACTIVE', 1, 0, ?, ?)",
            (now, now),
        )
        conn.commit()

    command.upgrade(cfg, "b1e2100000035")
    with sqlite3.connect(db_path) as conn:
        user_cols = {row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()}
        inv_cols = {row[1] for row in conn.execute("PRAGMA table_info(invitations)").fetchall()}
        assert {"denied_permissions", "all_servers_access"}.issubset(user_cols)
        assert {"server_ids_json", "denied_permissions_json", "all_servers_access"}.issubset(
            inv_cols
        )

        roles = {
            str(r[0]): json.loads(r[1])
            for r in conn.execute("SELECT name, permissions FROM roles").fetchall()
        }
        assert "owner" in roles and "global:*" in roles["owner"]
        assert roles["admin"] == ["admin:full"]
        assert {"server_admin", "viewer"}.issubset(roles)

        sa_roles = {
            r[0]
            for r in conn.execute(
                "SELECT r.name FROM roles r JOIN user_roles ur ON r.id = ur.role_id "
                "WHERE ur.user_id = 'u-sa'"
            ).fetchall()
        }
        assert "server_admin" in sa_roles
        view_roles = {
            r[0]
            for r in conn.execute(
                "SELECT r.name FROM roles r JOIN user_roles ur ON r.id = ur.role_id "
                "WHERE ur.user_id = 'u-view'"
            ).fetchall()
        }
        assert "viewer" in view_roles
        assert json.loads(
            conn.execute("SELECT server_ids_json FROM invitations WHERE id = 'inv-1'").fetchone()[0]
        ) == ["srv-1"]

    command.downgrade(cfg, "b1e2100000034")
    with sqlite3.connect(db_path) as conn:
        assert "denied_permissions" not in {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }

    command.upgrade(cfg, "b1e2100000035")
    with sqlite3.connect(db_path) as conn:
        assert "all_servers_access" in {
            row[1] for row in conn.execute("PRAGMA table_info(users)").fetchall()
        }


@pytest.mark.no_isolated_db
def test_migration_b1e2100000036_browser_sessions_and_retention_anchor_roundtrip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "mig_36.db"
    cfg = make_alembic_cfg(db_path)

    command.upgrade(cfg, "b1e2100000035")
    now = "2026-12-08T10:00:00"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, email, password_hash, display_name, is_active, "
            "denied_permissions, all_servers_access, created_at, updated_at) "
            "VALUES ('u-36', 'sessowner', 'sess@example.com', 'h', 'Sess Owner', 1, '[]', 1, ?, ?)",
            (now, now),
        )
        conn.execute(
            "INSERT INTO refresh_tokens (user_id, token_hash, expires_at, is_revoked, "
            "created_at, updated_at) VALUES ('u-36', 'legacy-unscoped-hash', ?, 0, ?, ?)",
            ("2026-12-20T10:00:00", now, now),
        )
        conn.commit()

    command.upgrade(cfg, "b1e2100000036")
    engine, insp = _sync_inspect(db_path)
    try:
        tables = set(insp.get_table_names())
        assert {"auth_sessions", "audit_retention_anchor"} <= tables

        session_cols = {c["name"] for c in insp.get_columns("auth_sessions")}
        assert {
            "id",
            "user_id",
            "remember_me",
            "last_activity_at",
            "idle_expires_at",
            "absolute_expires_at",
            "revoked_at",
            "device_label",
        } <= session_cols
        session_indexes = {i["name"] for i in insp.get_indexes("auth_sessions")}
        assert "ix_auth_sessions_user_id" in session_indexes

        rt_cols = {c["name"] for c in insp.get_columns("refresh_tokens")}
        assert {"session_id", "consumed_at", "replaces_token_id"} <= rt_cols
        rt_indexes = {i["name"] for i in insp.get_indexes("refresh_tokens")}
        assert {"ix_refresh_tokens_session_id", "ix_refresh_tokens_replaces_token_id"} <= rt_indexes
        rt_fks = {fk["name"] for fk in insp.get_foreign_keys("refresh_tokens")}
        assert {"fk_refresh_tokens_session_id", "fk_refresh_tokens_replaces_token_id"} <= rt_fks

        # Singleton check constraint on audit_retention_anchor (id = 1 only)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_retention_anchor "
                    "(id, last_pruned_audit_id, last_pruned_hash, pruned_row_count, "
                    "created_at, updated_at) VALUES (1, 10, :h, 10, :t, :t)"
                ),
                {"h": "a" * 64, "t": now},
            )
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO audit_retention_anchor "
                    "(id, last_pruned_audit_id, last_pruned_hash, pruned_row_count, "
                    "created_at, updated_at) VALUES (2, 11, :h, 1, :t, :t)"
                ),
                {"h": "b" * 64, "t": now},
            )

        # Insert a browser session and session-bound refresh token with lineage
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO auth_sessions "
                    "(id, user_id, remember_me, last_activity_at, idle_expires_at, "
                    "absolute_expires_at, created_at, updated_at) "
                    "VALUES ('sess-1', 'u-36', 0, :t, :t, :t, :t, :t)"
                ),
                {"t": now},
            )
            conn.execute(
                text(
                    "INSERT INTO refresh_tokens "
                    "(user_id, session_id, token_hash, expires_at, is_revoked, consumed_at, "
                    "created_at, updated_at) "
                    "VALUES ('u-36', 'sess-1', 'browser-sess-hash', :t, 0, :t, :t, :t)"
                ),
                {"t": now},
            )
    finally:
        engine.dispose()

    # Downgrade drops new tables/columns and MUST delete browser-session credentials
    command.downgrade(cfg, "b1e2100000035")
    with sqlite3.connect(db_path) as conn:
        tables_down = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "auth_sessions" not in tables_down
        assert "audit_retention_anchor" not in tables_down
        rt_cols_down = {
            row[1] for row in conn.execute("PRAGMA table_info(refresh_tokens)").fetchall()
        }
        assert "session_id" not in rt_cols_down
        assert "consumed_at" not in rt_cols_down
        assert "replaces_token_id" not in rt_cols_down
        remaining_hashes = {
            r[0] for r in conn.execute("SELECT token_hash FROM refresh_tokens").fetchall()
        }
        assert "browser-sess-hash" not in remaining_hashes
        assert "legacy-unscoped-hash" in remaining_hashes

    # Re-upgrade to head succeeds cleanly
    command.upgrade(cfg, "head")
    with sqlite3.connect(db_path) as conn:
        tables_up = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert {"auth_sessions", "audit_retention_anchor"} <= tables_up


# ── Head schema integrity, constraints, cascades, and behavioral migrations ─


@pytest.mark.no_isolated_db
def test_alembic_head_schema_constraints_and_cascades(tmp_path: Path) -> None:
    db_path = tmp_path / "head_schema.db"
    cfg = make_alembic_cfg(db_path)
    script = ScriptDirectory.from_config(cfg)

    assert script.get_heads() == [EXPECTED_ALEMBIC_HEAD] == [RELEASE_MINIMUM_DB_REVISION]

    command.upgrade(cfg, "head")
    engine, insp = _sync_inspect(db_path)
    try:
        tables = set(insp.get_table_names())
        assert {
            "servers",
            "backup_jobs",
            "panel_exposure",
            "server_repo_leases",
            "refresh_journals",
            "class_c_snapshots",
            "server_secrets",
            "server_dynamic_class_c",
            "server_data_templates",
            "server_github_connections",
            "github_webhook_deliveries",
            "server_upgrades",
            "loader_env_cache_entries",
            "panel_integration_secrets",
            "auth_sessions",
            "audit_retention_anchor",
        } <= tables

        # Partial unique index on active (terminal=0) refresh_journals per server
        with engine.connect() as conn:
            ddl = conn.execute(
                text(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type = 'index' AND name = 'ix_refresh_journals_server_active'"
                )
            ).scalar_one()
            assert "WHERE terminal = 0" in ddl

        def _insert_journal(jid: str, sid: str, terminal: bool) -> None:
            with engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO refresh_journals "
                        "(journal_id, server_id, fencing_token, phase, terminal, "
                        "live_path, staging_path, created_at, updated_at) "
                        "VALUES (:jid, :sid, 1, 'ready', :term, '/l', '/s', "
                        "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    ),
                    {"jid": jid, "sid": sid, "term": terminal},
                )

        _insert_journal("j-active-1", "srv-j1", terminal=False)
        with pytest.raises(IntegrityError):
            _insert_journal("j-active-2", "srv-j1", terminal=False)
        _insert_journal("j-done-1", "srv-j1", terminal=True)
        _insert_journal("j-done-2", "srv-j1", terminal=True)
        _insert_journal("j-active-3", "srv-j2", terminal=False)

        # FK cascade on server_dynamic_class_c + unique constraints on GitHub tables
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            conn.exec_driver_sql(
                "INSERT INTO servers (id, name, server_type, minecraft_version) "
                "VALUES ('srv-fk', 'FK', 'paper', '1.21')"
            )
            conn.exec_driver_sql(
                "INSERT INTO server_dynamic_class_c "
                "(id, server_id, relpath, reason, promoted_at, updated_at) "
                "VALUES ('dyn-1', 'srv-fk', 'config/a.yml', 'ast_diverged', "
                "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            conn.exec_driver_sql("DELETE FROM servers WHERE id = 'srv-fk'")
            assert (
                conn.exec_driver_sql("SELECT COUNT(*) FROM server_dynamic_class_c").scalar_one()
                == 0
            )

        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO servers (id, name, server_type, minecraft_version) "
                "VALUES ('srv-gh', 'GH', 'paper', '1.21')"
            )
            conn.execute(
                text(
                    "INSERT INTO server_github_connections "
                    "(id, server_id, remote_url, auth_method, wrapped_credential_dek, "
                    "kek_version, credential_nonce, credential_ciphertext, created_at, updated_at) "
                    "VALUES ('c1', 'srv-gh', 'https://github.com/o/r', 'pat', :b, 1, :n, :c, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"b": b"\x00" * 60, "n": b"\x00" * 12, "c": b"\x00" * 16},
            )
        with pytest.raises(IntegrityError), engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO server_github_connections "
                    "(id, server_id, remote_url, auth_method, wrapped_credential_dek, "
                    "kek_version, credential_nonce, credential_ciphertext, created_at, updated_at) "
                    "VALUES ('c2', 'srv-gh', 'https://github.com/o/r', 'pat', :b, 1, :n, :c, "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                ),
                {"b": b"\x00" * 60, "n": b"\x00" * 12, "c": b"\x00" * 16},
            )
    finally:
        engine.dispose()


@pytest.mark.no_isolated_db
def test_migration_b1e2100000025_and_0032_backup_columns_preserve_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_backup_cols.db"
    cfg = make_alembic_cfg(db_path)

    # b1e2100000025: adds pinned=false and preserves ix_backup_jobs_server_id across batch alter
    command.upgrade(cfg, "b1e2100000024")
    with sqlite3.connect(db_path) as conn:
        conn.execute("INSERT INTO backup_jobs (id, server_id) VALUES ('bak-legacy', 'srv-1')")
        conn.commit()

    command.upgrade(cfg, "b1e2100000025")
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT pinned FROM backup_jobs WHERE id = 'bak-legacy'").fetchone()
        assert row is not None and bool(row[0]) is False
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(backup_jobs)").fetchall()}
        assert "ix_backup_jobs_server_id" in indexes

    # b1e2100000032: adds tier='tier_1' NOT NULL and survives downgrade/re-upgrade
    command.upgrade(cfg, "b1e2100000032")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT tier FROM backup_jobs WHERE id = 'bak-legacy'").fetchone() == (
            "tier_1",
        )
        indexes = {r[1] for r in conn.execute("PRAGMA index_list(backup_jobs)").fetchall()}
        assert "ix_backup_jobs_server_tier" in indexes

    command.downgrade(cfg, "b1e2100000031")
    with sqlite3.connect(db_path) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(backup_jobs)").fetchall()}
        assert "tier" not in cols

    command.upgrade(cfg, "b1e2100000032")
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT tier FROM backup_jobs WHERE id = 'bak-legacy'").fetchone() == (
            "tier_1",
        )


@pytest.mark.no_isolated_db
def test_migration_b1e2100000027_refuses_open_v1_journal_until_settled(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_27_guard.db"
    cfg = make_alembic_cfg(db_path)

    command.upgrade(cfg, "b1e2100000026")
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO refresh_journals "
            "(journal_id, server_id, fencing_token, phase, terminal, "
            "class_c_snapshot_id, live_path, staging_path, created_at, updated_at) "
            "VALUES ('j-open', 'srv-1', 1, 'SWAPPING', 0, 'snap-v1', '/l', '/s', "
            "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        )
        conn.commit()

    with pytest.raises(RuntimeError, match="j-open"):
        command.upgrade(cfg, "b1e2100000027")

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE refresh_journals SET terminal = 1, phase = 'COMPLETED' "
            "WHERE journal_id = 'j-open'"
        )
        conn.commit()

    command.upgrade(cfg, "b1e2100000027")
    with sqlite3.connect(db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"class_c_snapshots", "server_secrets"} <= tables


@pytest.mark.no_isolated_db
def test_dormant_ledger_retirement_refuses_rows_and_round_trips_schema(tmp_path: Path) -> None:
    db_path = tmp_path / "retired-ledgers.db"
    cfg = make_alembic_cfg(db_path)
    previous = "b1e2100000038"
    command.upgrade(cfg, previous)
    retired = {
        "feature_flag_overrides", "feature_flags", "circuit_breaker_states",
        "saga_steps", "saga_instances", "dead_letter_events", "event_store",
    }

    with contextlib.closing(sqlite3.connect(db_path)) as conn:
        conn.execute(
            "INSERT INTO event_store (event_id, event_type, correlation_id, data_json, "
            "schema_version) VALUES ('legacy', 'old', '', '{}', 1)"
        )
        conn.execute(
            "INSERT INTO system_state (id, initialized, access_mode) VALUES (?, ?, ?)",
            ("preserved", 1, "LOCAL"),
        )
        conn.commit()

        with pytest.raises(RuntimeError, match=r"event_store.*not empty"):
            command.upgrade(cfg, "head")

        def tables() -> set[str]:
            return {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}

        assert retired <= tables()
        assert conn.execute("SELECT version_num FROM alembic_version").fetchone() == (previous,)
        assert conn.execute("SELECT event_id FROM event_store").fetchone() == ("legacy",)

        conn.execute("DELETE FROM event_store")
        conn.commit()
        command.upgrade(cfg, "head")
        assert retired.isdisjoint(tables())
        assert "backup_policies" in tables()
        active_row = "SELECT initialized FROM system_state WHERE id = 'preserved'"
        assert conn.execute(active_row).fetchone() == (1,)

        command.downgrade(cfg, previous)
        assert retired <= tables()
        assert conn.execute(active_row).fetchone() == (1,)
        assert conn.execute("SELECT event_id FROM event_store").fetchone() is None
        command.upgrade(cfg, "head")
        assert retired.isdisjoint(tables())


# ── DB revision floor & ancestry checks ─────────────────────────────────────


@pytest.fixture(scope="module")
def real_graph() -> dict[str, str | None]:
    return load_revision_parents(_ALEMBIC_DIR)


class TestDbRevisionEvaluation:
    @pytest.fixture
    def linear_parents(self) -> dict[str, str | None]:
        return {"001": None, "002": "001", "003": "002", "004": "003"}

    def test_release_minimum_is_unique_linear_head(self, real_graph: dict[str, str | None]) -> None:
        assert RELEASE_MINIMUM_DB_REVISION == EXPECTED_ALEMBIC_HEAD
        assert RELEASE_MINIMUM_DB_REVISION in real_graph
        referenced = {down for down in real_graph.values() if down is not None}
        heads = [r for r in real_graph if r not in referenced]
        assert heads == [RELEASE_MINIMUM_DB_REVISION]

        node: str | None = RELEASE_MINIMUM_DB_REVISION
        visited: list[str] = []
        while node is not None:
            visited.append(node)
            node = real_graph[node]
        roots = [r for r in real_graph if real_graph[r] is None]
        assert len(roots) == 1
        assert visited[-1] == roots[0]

    def test_ancestry_and_failure_modes(self, linear_parents: dict[str, str | None]) -> None:
        assert evaluate_revision([RELEASE_MINIMUM_DB_REVISION]).ok is True
        assert evaluate_revision(["004"], minimum_revision="003", parents=linear_parents).ok is True

        behind = evaluate_revision(["001"], minimum_revision="003", parents=linear_parents)
        assert behind.ok is False
        assert "behind" in behind.message.lower()
        assert "alembic upgrade head" in behind.message
        assert "://" not in behind.message

        missing = evaluate_revision([])
        assert missing.ok is False
        assert "no schema revision" in missing.message.lower()
        assert "alembic upgrade head" in missing.message

        assert (
            evaluate_revision(["deadbeef"], minimum_revision="003", parents=linear_parents).ok
            is False
        )
        assert (
            evaluate_revision(["002", "004"], minimum_revision="003", parents=linear_parents).ok
            is False
        )
        assert (
            evaluate_revision(
                ["detour-a"],
                minimum_revision="main-2",
                parents={"main-1": None, "main-2": "main-1", "detour-a": None},
            ).ok
            is False
        )
        assert (
            evaluate_revision(["002"], minimum_revision="ZZZ", parents=linear_parents).ok is False
        )

    @pytest.mark.asyncio
    @pytest.mark.no_isolated_db
    async def test_live_db_compatibility_states(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.persistence import db_revision

        db_file = tmp_path / "rev_live.db"
        engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}")
        database._engine = engine
        database._session_factory = async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False
        )
        try:
            # Uninitialized DB fails closed and must NOT create alembic_version
            status = await check_database_compatibility()
            assert status.ok is False
            async with engine.connect() as conn:
                exists = await conn.execute(
                    text(
                        "SELECT name FROM sqlite_master "
                        "WHERE type='table' AND name='alembic_version'"
                    )
                )
                assert exists.fetchone() is None

            async with engine.begin() as conn:
                await conn.execute(
                    text("CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)")
                )
                await conn.execute(text("INSERT INTO alembic_version VALUES ('001')"))

            behind = await check_database_compatibility()
            assert behind.ok is False
            assert "alembic upgrade head" in behind.message

            async with engine.begin() as conn:
                await conn.execute(
                    text("UPDATE alembic_version SET version_num = :r"),
                    {"r": RELEASE_MINIMUM_DB_REVISION},
                )
            assert (await check_database_compatibility()).ok is True

            # Compatible future descendant revision is accepted
            extended = dict(db_revision.load_revision_parents(_ALEMBIC_DIR))
            extended["future-01"] = RELEASE_MINIMUM_DB_REVISION
            monkeypatch.setattr(db_revision, "load_revision_parents", lambda _dir=None: extended)
            async with engine.begin() as conn:
                await conn.execute(text("UPDATE alembic_version SET version_num = 'future-01'"))
            future_status = await check_database_compatibility()
            assert future_status.ok is True
            assert "future-01" in future_status.message
        finally:
            await engine.dispose()


# ── DatabaseReconciler & Alembic logging preservation ───────────────────────


@pytest.mark.no_isolated_db
class TestDatabaseReconciler:
    def test_url_redaction_and_canonicalization(self) -> None:
        assert redact_db_url("sqlite+aiosqlite:///data/onx.db") == "sqlite+aiosqlite:///data/onx.db"
        assert (
            redact_db_url("postgresql+asyncpg://user:secret@localhost:5432/db")
            == "postgresql+asyncpg://user:****@localhost:5432/db"
        )
        assert redact_db_url("") == ""

        anchor = Path("/tmp/app_root/backend")
        expected = (anchor / "data/onx.db").resolve().as_posix()
        assert (
            canonicalize_db_url("sqlite+aiosqlite:///data/onx.db", anchor)
            == f"sqlite+aiosqlite:///{expected}"
        )
        assert (
            canonicalize_db_url("sqlite+aiosqlite:///:memory:", anchor)
            == "sqlite+aiosqlite:///:memory:"
        )
        assert (
            canonicalize_db_url("postgresql+asyncpg://localhost/db", anchor)
            == "postgresql+asyncpg://localhost/db"
        )

    def test_reconcile_fresh_idempotent_and_preserves_logging(self, tmp_path: Path) -> None:
        root_logger = logging.getLogger()
        target_logger = logging.getLogger("app.modules.versioning.application.scheduling.admission")
        target_logger.disabled = False
        initial_level = root_logger.level
        initial_handlers = list(root_logger.handlers)

        db_path = tmp_path / "fresh.db"
        reconciler = DatabaseReconciler(db_url=f"sqlite+aiosqlite:///{db_path.as_posix()}")
        _, target_head, _ = reconciler.resolve_migration_graph()
        assert target_head is not None

        res1 = reconciler.reconcile(auto_upgrade=True)
        assert res1.status == ReconcileStatus.RECONCILED
        assert res1.action_taken == ReconcileAction.INITIALIZE
        assert res1.verified_revision == target_head
        assert db_path.is_file()

        # Logging state must not be altered by in-process Alembic fileConfig
        assert root_logger.handlers == initial_handlers
        assert root_logger.level == initial_level
        assert target_logger.disabled is False

        res2 = reconciler.reconcile(auto_upgrade=True)
        assert res2.status == ReconcileStatus.READY
        assert res2.action_taken == ReconcileAction.NONE

    def test_reconcile_outdated_creates_backup_and_upgrades(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        db_path = tmp_path / "outdated.db"
        db_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"
        reconciler = DatabaseReconciler(db_url=db_url)
        _, target_head, _ = reconciler.resolve_migration_graph()

        monkeypatch.setenv("ONX_DATABASE_URL", db_url)
        command.upgrade(reconciler.get_alembic_config(), "001")
        assert reconciler.inspect_current_revisions()[0] == ["001"]

        result = reconciler.reconcile(auto_upgrade=True)
        assert result.status == ReconcileStatus.RECONCILED
        assert result.action_taken == ReconcileAction.UPGRADE
        assert result.verified_revision == target_head
        assert result.backup_path is not None and Path(result.backup_path).is_file()

    def test_reconcile_blocks_unsafe_and_check_only_states(self, tmp_path: Path) -> None:
        # Unknown revision
        unknown_db = tmp_path / "unknown.db"
        with contextlib.closing(sqlite3.connect(unknown_db)) as conn:
            conn.execute(
                "CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL PRIMARY KEY)"
            )
            conn.execute("INSERT INTO alembic_version VALUES ('unknown_rev_999')")
            conn.commit()
        res_unknown = DatabaseReconciler(
            db_url=f"sqlite+aiosqlite:///{unknown_db.as_posix()}"
        ).reconcile(auto_upgrade=True)
        assert res_unknown.status == ReconcileStatus.BLOCKED_UNSAFE
        assert "unknown schema revision" in res_unknown.message

        # Multiple heads
        multi_db = tmp_path / "multi.db"
        with contextlib.closing(sqlite3.connect(multi_db)) as conn:
            conn.execute("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)")
            conn.execute("INSERT INTO alembic_version VALUES ('001')")
            conn.execute("INSERT INTO alembic_version VALUES ('002')")
            conn.commit()
        res_multi = DatabaseReconciler(
            db_url=f"sqlite+aiosqlite:///{multi_db.as_posix()}"
        ).reconcile(auto_upgrade=True)
        assert res_multi.status == ReconcileStatus.BLOCKED_UNSAFE
        assert "multiple" in res_multi.message

        # Check-only mode on uninitialized DB
        check_db = tmp_path / "check_only.db"
        res_check = DatabaseReconciler(
            db_url=f"sqlite+aiosqlite:///{check_db.as_posix()}"
        ).reconcile(auto_upgrade=False)
        assert res_check.status == ReconcileStatus.BLOCKED_UNSAFE
        assert "auto_upgrade is False" in res_check.message

    def test_reconcile_lock_and_cli_json(self, tmp_path: Path) -> None:
        lock_file = tmp_path / "reconcile.lock"
        lock1 = ReconcileLock(lock_path=lock_file, timeout_sec=0.5)
        lock2 = ReconcileLock(lock_path=lock_file, timeout_sec=0.05)
        assert lock1.acquire() is True
        assert lock2.acquire() is False
        lock1.release()
        assert lock2.acquire() is True
        lock2.release()

        cli_db = tmp_path / "cli.db"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "app.core.persistence.reconciler",
                "--json",
                "--db-url",
                f"sqlite+aiosqlite:///{cli_db.as_posix()}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout.strip())
        assert data["status"] == "RECONCILED"
        assert data["action_taken"] == "INITIALIZE"

    def test_reconciler_and_backend_engine_target_consistency(self, tmp_path: Path) -> None:
        import asyncio

        test_db = tmp_path / "unified.db"
        url = f"sqlite+aiosqlite:///{test_db.as_posix()}"
        res = DatabaseReconciler(db_url=url).reconcile(auto_upgrade=True)
        assert res.status == ReconcileStatus.RECONCILED

        async def _check() -> None:
            database.init(settings=AppSettings(database_url=url))
            try:
                assert (await check_database_compatibility()).ok is True
            finally:
                await database.close()

        asyncio.run(_check())


# ── DatabaseEngine lifecycle & legacy DB anchoring ──────────────────────────


@pytest.mark.asyncio
@pytest.mark.no_isolated_db
class TestDatabaseEngineLifecycle:
    async def test_init_session_and_idempotent_close(self) -> None:
        db = DatabaseEngine(AppSettings(database_url="sqlite+aiosqlite:///:memory:"))
        await db.close()  # uninitialized close is a no-op
        db.init()
        async with db.session_factory() as session:
            assert session.is_active
        await db.close()
        assert db._engine is None
        assert db._session_factory is None

    async def test_legacy_db_copy_only_when_anchored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Unanchored CWD stray legacy DB must NOT be copied into nested target dir
        monkeypatch.chdir(tmp_path)
        (tmp_path / IDENTITY.db_filename_legacy).write_text("stray-cwd")
        nested_dir = tmp_path / "app" / "data"
        nested_dir.mkdir(parents=True)
        nested_target = nested_dir / IDENTITY.db_filename_new

        db1 = DatabaseEngine(
            AppSettings(database_url=f"sqlite+aiosqlite:///{nested_target.as_posix()}")
        )
        try:
            db1.init()
            assert not nested_target.exists() or nested_target.read_bytes() != b"stray-cwd"
        finally:
            await db1.close()

        # Anchored legacy DB in the same data dir IS migrated
        anchored_dir = tmp_path / "data"
        anchored_dir.mkdir()
        (anchored_dir / IDENTITY.db_filename_legacy).write_text("anchored-legacy")
        anchored_target = anchored_dir / IDENTITY.db_filename_new

        db2 = DatabaseEngine(
            AppSettings(database_url=f"sqlite+aiosqlite:///{anchored_target.as_posix()}")
        )
        try:
            db2.init()
            assert anchored_target.read_text() == "anchored-legacy"
        finally:
            await db2.close()


@pytest.mark.asyncio
async def test_base_repository_update_returns_merged_entity() -> None:
    session = AsyncMock()
    original = object()
    merged = object()
    session.merge.return_value = merged

    result = await BaseRepository(session, object).update(original)
    session.merge.assert_awaited_once_with(original)
    session.flush.assert_awaited_once()
    assert result is merged


# ── SQLite locking remediation ──────────────────────────────────────────────


class _DummyLockCommand(Command):
    name: str


class _FlakyLockingHandler(CommandHandler[_DummyLockCommand]):
    def __init__(self, fail_count: int) -> None:
        self.attempts = 0
        self.fail_count = fail_count

    async def handle(self, command: _DummyLockCommand) -> CommandResult:
        _ = command
        self.attempts += 1
        if self.attempts <= self.fail_count:
            raise OperationalError("INSERT INTO foo", {}, Exception("database is locked"))
        return CommandResult(success=True, data={"attempts": self.attempts})


@pytest.mark.asyncio
class TestSqliteLockingRemediation:
    async def test_busy_retry_middleware_recovers_and_exhausts(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        bus = CommandBus()
        bus.add_middleware(DatabaseBusyRetryMiddleware(max_retries=3, initial_delay=0.0))
        handler = _FlakyLockingHandler(fail_count=2)
        bus.register(_DummyLockCommand, handler)

        ok_res = await bus.send(_DummyLockCommand(name="recover"))
        assert ok_res.success is True
        assert ok_res.data == {"attempts": 3}

        bus2 = CommandBus()
        bus2.add_middleware(DatabaseBusyRetryMiddleware(max_retries=2, initial_delay=0.0))
        exhausted = _FlakyLockingHandler(fail_count=3)
        bus2.register(_DummyLockCommand, exhausted)

        fail_res = await bus2.send(_DummyLockCommand(name="exhaust"))
        assert fail_res.success is False
        assert fail_res.error_code == "UNEXPECTED_ERROR"
        assert fail_res.error == "Command failed unexpectedly"
        assert fail_res.details is None
        assert "database is locked" not in caplog.text
        assert "INSERT INTO foo" not in caplog.text
        assert exhausted.attempts == 2

    async def test_post_commit_branch_and_commit_with_activity_subscriber(
        self, tmp_path: Path
    ) -> None:
        server_id = f"srv-lock-{uuid.uuid4().hex[:8]}"
        server_dir = tmp_path / server_id
        server_dir.mkdir(parents=True)
        (server_dir / "server.properties").write_text("motd=test\n")

        async with database.session_factory() as sess:
            sess.add(
                ServerModel(
                    id=server_id,
                    name="LockTestServer",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    status="STOPPED",
                    root_path=str(server_dir),
                    port=25565,
                    mode="advanced",
                )
            )
            await sess.commit()

        event_bus = EventBus()
        activity_repo = SQLActivityRepository()
        subscriber = ActivityEventSubscriber(activity_repo)
        event_bus.subscribe("BranchCreatedEvent", subscriber)
        event_bus.subscribe("CommitCreatedEvent", subscriber)

        branch_res = await asyncio.wait_for(
            CreateBranchHandler(event_bus=event_bus).handle(
                CreateBranchCommand(server_id=server_id, name=f"feat-{uuid.uuid4().hex[:6]}")
            ),
            timeout=3.0,
        )
        assert branch_res.success is True and branch_res.entity_id is not None

        async with database.session_factory() as sess:
            assert await SQLVersioningRepository(sess).get_branch(branch_res.entity_id) is not None

        with (
            patch(
                "app.modules.versioning.infrastructure.storage_probe.StorageCapabilityProbe.assert_supports_reflink"
            ),
            patch(
                "app.modules.versioning.infrastructure.btrfs_zfs_driver.BtrfsZfsSnapshotDriver.create_snapshot",
                return_value=1024,
            ),
        ):
            commit_res = await asyncio.wait_for(
                CreateCommitHandler(event_bus=event_bus).handle(
                    CreateCommitCommand(
                        server_id=server_id, message="Lock test commit", branch_name="main"
                    )
                ),
                timeout=3.0,
            )
        assert commit_res.success is True and commit_res.entity_id is not None

        activities, _ = await activity_repo.list_by_server(server_id, limit=10)
        types = {a.event_type for a in activities}
        assert {"versioning.branch_created", "versioning.commit_created"} <= types

    async def test_collector_psutil_runs_outside_session(self) -> None:
        server_id = f"srv-met-{uuid.uuid4().hex[:8]}"
        async with database.session_factory() as sess:
            sess.add(
                ServerModel(
                    id=server_id,
                    name="MetricsTestServer",
                    server_type="paper",
                    minecraft_version="1.21.4",
                    status="RUNNING",
                    root_path=f"/tmp/servers/{server_id}",
                    deployment_pid=999999,
                    port=25565,
                )
            )
            await sess.commit()

        called: list[int] = []

        def fake_collect(pid: int, _cache: object) -> tuple[float, float]:
            called.append(pid)
            return (512.0, 15.0)

        with (
            patch(
                "app.modules.monitoring.infrastructure.collector._collect_process_metrics",
                side_effect=fake_collect,
            ),
            patch(
                "app.modules.monitoring.infrastructure.repository.SQLMetricRepository.record",
                new_callable=AsyncMock,
            ),
        ):
            metric = await MetricsCollector().collect(server_id)
            assert metric.ram_used_mb == 512.0
            assert metric.cpu_percent == 15.0
            assert called == [999999]


# ── Stray DB hygiene checker ────────────────────────────────────────────────


def _load_stray_db_checker():
    script = _REPO_ROOT / "scripts" / "check-stray-db"
    loader = SourceFileLoader("check_stray_db", str(script))
    spec = spec_from_loader("check_stray_db", loader)
    assert spec is not None
    module = module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_check_stray_db_detection_and_clean_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod = _load_stray_db_checker()
    assert mod.main() == 0

    monkeypatch.setattr(mod, "_CHECK_DIRS", (tmp_path,))
    assert mod.find_stray_db_files() == []

    files = [tmp_path / "stray.db", tmp_path / "a.db-wal", tmp_path / "a.db-shm"]
    for f in files:
        f.write_text("x")
    assert sorted(mod.find_stray_db_files()) == sorted(files)
