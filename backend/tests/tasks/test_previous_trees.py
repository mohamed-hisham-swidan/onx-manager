from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.core.host_state import ensure_host_state_layout
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.infrastructure.refresh_journal import (
    RefreshJournalRepository,
    write_server_recovery_fence,
)
from app.tasks.definitions.cleanup_task import run_cleanup_task


async def test_periodic_expiry_respects_journal_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "servers"
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(root))
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "state"))
    layout = ensure_host_state_layout()
    repo = RefreshJournalRepository(layout)
    records = {}
    now = datetime.now(UTC)
    for sid in ("expired", "exchange", "active", "future", "fenced", "busy", "unsafe"):
        live = root / sid
        live.mkdir(parents=True)
        stage = root / f"{sid}.staging"
        previous = root / f"{sid}.prev"
        tree = stage if sid == "exchange" else previous
        if sid == "unsafe":
            tree.symlink_to(live, target_is_directory=True)
        else:
            tree.mkdir()
        record = await repo.create(
            server_id=sid,
            fencing_token=1,
            live_path=live,
            staging_path=stage,
            previous_path=previous,
            used_exchange=sid == "exchange",
            retention_policy="72h" if sid == "exchange" else "24h",
        )
        record = await repo.transition(
            record.journal_id,
            fencing_token=1,
            phase="ROLLING_BACK" if sid == "active" else "COMPLETED",
            previous_tree_retained=True,
            previous_tree_expires_at=now + timedelta(hours=1 if sid == "future" else -1),
        )
        records[sid] = (record.journal_id, tree)
    write_server_recovery_fence(layout, "fenced", reason="manual review")
    params = {
        "cleanup_backup_artifacts": False,
        "cleanup_idempotency": False,
        "cleanup_metrics": False,
    }
    async with RepoLeaseManager(locks_dir=layout.locks).acquire("busy", holder="deploy"):
        counts = await run_cleanup_task(params)
        assert counts["previous_trees_deleted"] == 2
        assert not (await run_cleanup_task(params)).get("previous_trees_deleted")
    for sid, (journal_id, tree) in records.items():
        kept = sid not in {"expired", "exchange"}
        assert tree.is_dir() is kept
        row = await repo.get(journal_id)
        assert row is not None and row.previous_tree_retained is kept
        assert (row.previous_tree_expires_at is not None) is kept
