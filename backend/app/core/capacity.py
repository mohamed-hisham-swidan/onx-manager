"""Durable peak disk admission shared by cooperating tasks and processes."""

from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy.engine import make_url

from app.core.config import AppSettings
from app.core.exceptions import ConflictError, InfrastructureError, InsufficientStorageError

SQLITE_HEADROOM_BYTES = 256 * 1024 * 1024


def _existing_path(path: Path) -> Path:
    # Do not silently climb past permission errors or a broken mount symlink.
    for candidate in (path, *path.parents):
        try:
            candidate.lstat()
        except FileNotFoundError:
            continue
        return candidate.resolve(strict=True)
    raise FileNotFoundError(path)


def _disk_space(path: Path) -> tuple[int, int]:
    anchor = _existing_path(path)
    return anchor.stat().st_dev, shutil.disk_usage(anchor).free


class PeakDiskBudget:
    """Reserve future allocation by device, not by directory or logical volume name.

    The sidecar lives beside the panel database. `BEGIN IMMEDIATE` serializes the
    admission check and commit across processes. Reservations survive restart;
    the journal/task owner must reconcile them after verifying its own cleanup.
    Nothing expires by age. Unmanaged writers do not participate.
    """

    def __init__(self, settings: AppSettings | None = None) -> None:
        url = make_url((settings or AppSettings()).database_url)
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            raise InfrastructureError(
                "Durable disk admission requires a file-backed SQLite database"
            )
        db_path = Path(url.database)
        if not db_path.is_absolute():
            db_path = Path(__file__).resolve().parents[2] / db_path
        # The correct parent is the same backend root resolved in persistence/db.py.
        self.ledger = db_path.resolve().with_suffix(".capacity.sqlite3")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            self.ledger.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.ledger, timeout=5)
            try:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS disk_reservations ("
                    "owner TEXT NOT NULL, path TEXT NOT NULL, bytes INTEGER NOT NULL, "
                    "PRIMARY KEY(owner, path))"
                )
                yield db
                db.commit()
            finally:
                db.close()
        except (OSError, sqlite3.Error) as exc:
            raise InfrastructureError(
                "Could not establish durable disk admission", retryable=True
            ) from exc

    def reserve(self, owner: str, requirements: Iterable[tuple[Path, int]]) -> None:
        self._reserve(owner, requirements, reconcile=False)

    def reconcile(self, owner: str, requirements: Iterable[tuple[Path, int]]) -> None:
        """Replace a live owner's peak only after it proves the new remaining bytes."""
        self._reserve(owner, requirements, reconcile=True)

    def _reserve(
        self, owner: str, requirements: Iterable[tuple[Path, int]], *, reconcile: bool
    ) -> None:
        if not owner:
            raise ValueError("Disk admission requires a durable task or journal owner")
        requested: dict[str, int] = {}
        for path, size in requirements:
            if type(size) is not int or size <= 0:
                raise ValueError("Disk admission requires positive integer byte limits")
            key = str(path.absolute())
            requested[key] = requested.get(key, 0) + size
        if not requested:
            raise ValueError("Disk admission requires at least one bounded allocation")

        with self._transaction() as db:
            existing: dict[str, int] = {}
            occupied: dict[str, int] = {}
            for held_owner, path, size in db.execute(
                "SELECT owner, path, bytes FROM disk_reservations"
            ):
                collection = existing if owner == held_owner else occupied
                collection[path] = collection.get(path, 0) + size
            if existing and not reconcile:
                if existing == requested:
                    return
                raise ConflictError(
                    "Disk reservation owner already has a different peak allocation"
                )
            if reconcile and not existing:
                raise ConflictError(
                    "Cannot reconcile a disk reservation without its existing owner"
                )

            # Resolve paths on every admission, including retained reservations, so
            # remount/reboot cannot strand the accounting under an obsolete st_dev.
            observations: dict[int, tuple[int, str]] = {}
            totals: dict[int, int] = {}
            wal_path = str(self.ledger.parent)
            for path in occupied.keys() | requested.keys() | {wal_path}:
                device, free = _disk_space(Path(path))
                if device not in observations or free < observations[device][0]:
                    observations[device] = (free, path)
                totals[device] = (
                    totals.get(device, 0)
                    + occupied.get(path, 0)
                    + requested.get(path, 0)
                    + (SQLITE_HEADROOM_BYTES if path == wal_path else 0)
                )
            for device, total in totals.items():
                free, path = observations[device]
                if total > free:
                    raise InsufficientStorageError(
                        "Insufficient free space for concurrent peak allocations "
                        "and SQLite headroom",
                        details={"path": path, "required_bytes": total, "available_bytes": free},
                    )

            if existing:
                db.execute("DELETE FROM disk_reservations WHERE owner = ?", (owner,))
            db.executemany(
                "INSERT INTO disk_reservations(owner, path, bytes) VALUES (?, ?, ?)",
                ((owner, path, size) for path, size in requested.items()),
            )

    def release(self, owner: str) -> bool:
        with self._transaction() as db:
            return bool(
                db.execute("DELETE FROM disk_reservations WHERE owner = ?", (owner,)).rowcount
            )
