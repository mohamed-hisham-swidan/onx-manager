"""Cross-platform safe_paths (Windows branch) and missing-Docker regressions.

``open_windows_file`` is the portable path used when ``os.name == "nt"``; these
tests call it directly on every host so Linux/macOS CI exercises the same
validation Windows production code takes, without patching ``os.name``.
"""

from __future__ import annotations

import logging
import os
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

from app.core import safe_paths
from app.core.allowlist import SymlinkEscapeError
from app.modules.versioning.infrastructure import port_allocator


def _resolved_root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    # Resolve symlinked temp parents (e.g. macOS /var -> /private/var) so the
    # Windows-branch parent walk only sees real directories on this host.
    return root.resolve()


def test_open_windows_file_binary_nested_create_read(tmp_path: Path) -> None:
    root = _resolved_root(tmp_path)
    payload = b"\x00\xff\r\n\x1a binary payload \x00\xfe\n"

    fd = safe_paths.open_windows_file(
        str(root),
        "a/b/c/data.bin",
        flags=os.O_CREAT | os.O_WRONLY,
        mode=0o644,
        allow_create_parents=True,
    )
    try:
        assert os.write(fd, payload) == len(payload)
    finally:
        os.close(fd)
    assert (root / "a" / "b" / "c" / "data.bin").read_bytes() == payload

    fd = safe_paths.open_windows_file(str(root), "a/b/c/data.bin")
    try:
        assert os.read(fd, len(payload) + 16) == payload
    finally:
        os.close(fd)


def test_open_windows_file_directory_rejected_before_os_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _resolved_root(tmp_path)
    (root / "subdir").mkdir()
    calls: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def _spy(*args: object, **kwargs: object) -> int:
        calls.append((args, kwargs))
        raise AssertionError("os.open must not be called for a directory target")

    monkeypatch.setattr(safe_paths.os, "open", _spy)
    with pytest.raises(IsADirectoryError):
        safe_paths.open_windows_file(str(root), "subdir")
    assert calls == []


def test_open_windows_file_symlink_reparse_and_containment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _resolved_root(tmp_path)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir(parents=True)
    (outside / "secret.txt").write_bytes(b"secret")

    # Traversal / absolute relpaths are refused lexically on every host.
    for rel in ("../outside/secret.txt", "a/../../outside.txt", "/absolute.txt"):
        with pytest.raises(ValueError):
            safe_paths.open_windows_file(str(root), rel)

    # Real symlinks, where the host permits creating them.
    try:
        (root / "link").symlink_to(outside, target_is_directory=True)
        (root / "final-link").symlink_to(outside / "secret.txt")
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:  # ERROR_PRIVILEGE_NOT_HELD
            raise
        # Keep testing both components and reparse rejection without link privileges.
        original = Path.is_symlink

        def is_symlink(path: Path) -> bool:
            return path in (root / "link", root / "final-link") or original(path)

        monkeypatch.setattr(Path, "is_symlink", is_symlink)
    for rel in ("link/secret.txt", "final-link"):
        with pytest.raises(SymlinkEscapeError):
            safe_paths.open_windows_file(str(root), rel)

    # Simulated NTFS reparse point on a regular file, portable to POSIX hosts:
    # only the named leaf reports FILE_ATTRIBUTE_REPARSE_POINT via lstat.
    leaf = root / "reparse.txt"
    leaf.write_bytes(b"data")
    real_lstat = os.lstat

    def _fake_lstat(path: object, *args: object, **kwargs: object) -> types.SimpleNamespace:
        real = real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]
        attrs = (
            stat.FILE_ATTRIBUTE_REPARSE_POINT
            if Path(str(path)).name == "reparse.txt"
            else getattr(real, "st_file_attributes", 0)
        )
        return types.SimpleNamespace(st_mode=real.st_mode, st_file_attributes=attrs)

    monkeypatch.setattr(safe_paths.os, "lstat", _fake_lstat)
    assert safe_paths.is_reparse_or_symlink(leaf) is True
    with pytest.raises(SymlinkEscapeError):
        safe_paths.open_windows_file(str(root), "reparse.txt")


def test_open_windows_file_without_o_nofollow_or_dir_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _resolved_root(tmp_path)
    (root / "file.txt").write_bytes(b"portable")
    original_name = os.name
    # Simulate a host without POSIX-only constants without changing os.name.
    for attr in ("O_NOFOLLOW", "O_DIRECTORY", "O_BINARY"):
        monkeypatch.delattr(os, attr, raising=False)

    seen_kwargs: list[dict[str, object]] = []
    real_open = os.open

    def _spy(path: object, flags: int, mode: int = 0o777, **kwargs: object) -> int:
        seen_kwargs.append(kwargs)
        return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(safe_paths.os, "open", _spy)
    fd = safe_paths.open_windows_file(str(root), "file.txt")
    try:
        assert os.read(fd, 64) == b"portable"
    finally:
        os.close(fd)

    assert seen_kwargs, "expected the Windows-branch open to go through os.open"
    assert all("dir_fd" not in kwargs for kwargs in seen_kwargs)
    assert os.name == original_name


async def test_async_get_live_docker_published_ports_missing_docker(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def _missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(port_allocator.subprocess, "run", _missing)
    with caplog.at_level(logging.DEBUG, logger=port_allocator.logger.name):
        result = await port_allocator.async_get_live_docker_published_ports()
    assert result == set()
    assert "Docker CLI unavailable; no published ports observed" in caplog.text


async def test_files_resolve_windows_allows_final_symlink_delete_and_blocks_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from app.api.v1.routers import files as files_router

    root = _resolved_root(tmp_path)
    (root / "real").mkdir()
    (root / "real" / "keep.txt").write_text("keep", encoding="utf-8")
    outside = (tmp_path / "outside").resolve()
    outside.mkdir(parents=True)
    (outside / "victim.txt").write_text("v", encoding="utf-8")

    try:
        (root / "link").symlink_to(root / "real", target_is_directory=True)
        (root / "broken").symlink_to(root / "nope")
        (root / "esc").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) != 1314:
            raise
        pytest.skip("Windows symlink privilege not held")

    # resolve_windows_path(allow_final_symlink=True) allows leaf symlinks only.
    assert Path(
        safe_paths.resolve_windows_path(str(root), "link", allow_final_symlink=True)
    ) == root / "link"
    assert Path(
        safe_paths.resolve_windows_path(str(root), "broken", allow_final_symlink=True)
    ) == root / "broken"
    with pytest.raises(SymlinkEscapeError):
        safe_paths.resolve_windows_path(str(root), "esc/victim.txt", allow_final_symlink=True)

    # Non-symlink NTFS reparse points remain rejected even when allow_final_symlink=True.
    junc = root / "reparse_leaf"
    junc.write_bytes(b"data")
    real_lstat = os.lstat

    def _fake_lstat(path: object, *args: object, **kwargs: object) -> types.SimpleNamespace:
        real = real_lstat(path, *args, **kwargs)  # type: ignore[arg-type]
        attrs = (
            stat.FILE_ATTRIBUTE_REPARSE_POINT
            if Path(str(path)).name == "reparse_leaf"
            else getattr(real, "st_file_attributes", 0)
        )
        return types.SimpleNamespace(st_mode=real.st_mode, st_file_attributes=attrs)

    with monkeypatch.context() as mp:
        mp.setattr(safe_paths.os, "lstat", _fake_lstat)
        with pytest.raises(SymlinkEscapeError):
            safe_paths.resolve_windows_path(
                str(root), "reparse_leaf", allow_final_symlink=True
            )

    # Exercise _resolve_server_file_path on the Windows branch.
    monkeypatch.setattr(files_router, "_is_posix", lambda: False)
    scope = types.SimpleNamespace(root_path=root, read_only=False, git_scoped=False)
    qb = types.SimpleNamespace(ask=AsyncMock(return_value=scope))

    _, target, rel_str, _, _ = await files_router._resolve_server_file_path(
        "srv-1", "link", qb, must_exist=True, follow_symlink=False
    )
    assert target == root / "link" and rel_str == "link"

    _, broken_target, broken_rel, _, _ = await files_router._resolve_server_file_path(
        "srv-1", "broken", qb, must_exist=True, follow_symlink=False
    )
    assert broken_target == root / "broken" and broken_rel == "broken"

    _, dot_target, dot_rel, _, _ = await files_router._resolve_server_file_path(
        "srv-1", ".", qb, must_exist=True, follow_symlink=True
    )
    assert dot_target == root and dot_rel == ""

    with pytest.raises(HTTPException) as esc_del:
        await files_router._resolve_server_file_path(
            "srv-1", "esc/victim.txt", qb, must_exist=True, follow_symlink=False
        )
    assert esc_del.value.status_code == 403

    with pytest.raises(HTTPException) as esc_read:
        await files_router._resolve_server_file_path(
            "srv-1", "esc", qb, must_exist=True, follow_symlink=True
        )
    assert esc_read.value.status_code == 403


@pytest.mark.skipif(sys.platform != "win32", reason="Real NTFS junction requires Windows")
def test_real_ntfs_junction_rejected_by_check_windows_path(tmp_path: Path) -> None:
    """Create a real NTFS junction (no admin rights required) and verify traversal is rejected."""
    root = _resolved_root(tmp_path)
    outside = (tmp_path / "outside").resolve()
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "secret.txt").write_bytes(b"secret")

    junc = root / "junc"
    res = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junc), str(outside)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    try:
        assert safe_paths.is_reparse_or_symlink(junc) is True
        with pytest.raises(SymlinkEscapeError):
            safe_paths.check_windows_path(junc / "secret.txt")
        with pytest.raises(SymlinkEscapeError):
            safe_paths.open_windows_file(str(root), "junc/secret.txt")
    finally:
        if os.path.lexists(junc):
            os.rmdir(junc)
