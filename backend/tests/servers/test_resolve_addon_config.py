"""Addon config import must never overwrite or follow destination paths."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from app.api.v1.routers.files import _import_class_b_files


def _simulate_check_create_race(monkeypatch: pytest.MonkeyPatch, *names: str) -> None:
    """Make existence checks miss the destination, as if it appeared after the check."""
    real_lexists = os.path.lexists

    def fake_lexists(path: str | Path) -> bool:
        text = str(path)
        if any(text.endswith(name) for name in names):
            return False
        return real_lexists(path)

    monkeypatch.setattr(os.path, "lexists", fake_lexists)


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only descriptor import tests")
def test_import_never_overwrites_existing_destination_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_root = tmp_path / "live"
    worktree_root = tmp_path / "worktree"
    _write(live_root / "config" / "alexsmobs.toml", "live-content\n")
    _write(worktree_root / "config" / "alexsmobs.toml", "existing-content\n")
    _simulate_check_create_race(monkeypatch, "alexsmobs.toml")

    imported = _import_class_b_files(live_root, worktree_root, ["config/alexsmobs.toml"])

    assert imported == 0
    assert (worktree_root / "config" / "alexsmobs.toml").read_text() == "existing-content\n"


@pytest.mark.skipif(os.name != "posix", reason="POSIX-only descriptor import tests")
def test_import_never_follows_symlink_at_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    live_root = tmp_path / "live"
    worktree_root = tmp_path / "worktree"
    _write(live_root / "config" / "alexsmobs.toml", "live-content\n")
    _write(worktree_root / "decoy.toml", "decoy-original\n")
    (worktree_root / "config").mkdir(parents=True, exist_ok=True)
    dest_link = worktree_root / "config" / "alexsmobs.toml"
    dest_link.symlink_to(worktree_root / "decoy.toml")
    _simulate_check_create_race(monkeypatch, "alexsmobs.toml", "decoy.toml")

    imported = _import_class_b_files(live_root, worktree_root, ["config/alexsmobs.toml"])

    assert imported == 0
    assert dest_link.is_symlink()
    assert (worktree_root / "decoy.toml").read_text() == "decoy-original\n"
    assert dest_link.read_text() == "decoy-original\n"
