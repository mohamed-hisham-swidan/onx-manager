from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from app.core import capacity
from app.core.config import AppSettings
from app.core.exceptions import ConflictError, InsufficientStorageError

pytestmark = pytest.mark.no_isolated_db


def _settings(tmp_path: Path) -> AppSettings:
    return AppSettings(database_url=f"sqlite+aiosqlite:///{tmp_path / 'panel.sqlite3'}")


def test_peak_admission_is_atomic_across_instances(tmp_path: Path, monkeypatch) -> None:
    ledger_dir = tmp_path
    device_a = tmp_path / "a"
    device_b = tmp_path / "b"
    monkeypatch.setattr(
        capacity,
        "_disk_space",
        lambda path: (
            (0, capacity.SQLITE_HEADROOM_BYTES + 20)
            if path == ledger_dir
            else (1, 100)
            if path == device_a
            else (2, 80)
        ),
    )
    settings = _settings(tmp_path)
    barrier = Barrier(2)

    def admit(owner: str) -> str | None:
        budget = capacity.PeakDiskBudget(settings)
        barrier.wait()
        try:
            budget.reserve(owner, [(device_a, 35), (device_a, 25), (device_b, 50)])
        except InsufficientStorageError:
            return None
        return owner

    with ThreadPoolExecutor(2) as pool:
        won = [owner for owner in pool.map(admit, ["task:1", "task:2"]) if owner]
    assert len(won) == 1
    # A fresh instance still sees the full durable reservation across both devices.
    budget = capacity.PeakDiskBudget(settings)
    with pytest.raises(InsufficientStorageError):
        budget.reserve("task:3", [(device_b, 31)])
    with pytest.raises(InsufficientStorageError):
        budget.reserve("task:3", [(ledger_dir, 21)])
    assert not budget.release("task:3")
    assert budget.release(won[0])
    budget.reserve("task:3", [(device_a, 100), (device_b, 80), (ledger_dir, 20)])


def test_reconcile_or_failed_admission_never_drops_prior_peak(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        capacity, "_disk_space", lambda _p: (1, capacity.SQLITE_HEADROOM_BYTES + 100)
    )
    budget = capacity.PeakDiskBudget(_settings(tmp_path))
    path = tmp_path / "incoming"
    budget.reserve("journal:1", [(path, 80)])
    budget.reserve("journal:1", [(path, 80)])
    with pytest.raises(ConflictError):
        budget.reserve("journal:1", [(path, 20)])
    with pytest.raises(InsufficientStorageError):
        budget.reconcile("journal:1", [(path, 101)])
    with pytest.raises(InsufficientStorageError):
        budget.reserve("journal:2", [(path, 21)])
    budget.reconcile("journal:1", [(path, 20)])
    budget.reserve("journal:2", [(path, 80)])
