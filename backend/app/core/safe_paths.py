"""Rooted file access: descriptor traversal on POSIX, checked paths on Windows."""

import os
import stat
from pathlib import Path

from app.core import allowlist
from app.core.allowlist import SymlinkEscapeError, validate_canonical_relpath

try:
    from ntpath import isreserved
except ImportError:  # Python 3.12
    from pathlib import PureWindowsPath

    def isreserved(name: str) -> bool:
        return PureWindowsPath(name).is_reserved()


def is_reparse_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def check_windows_path(path: Path) -> None:
    """Reject redirection before resolving a path or creating missing directories."""
    absolute = path.absolute()
    for part in (*reversed(absolute.parents), absolute):
        if is_reparse_or_symlink(part):
            raise SymlinkEscapeError(f"Symlink or reparse point rejected: {part}")


def resolve_windows_path(
    root_dir: str, rel_path: str, *, allow_create_parents: bool = False,
    create_directory: bool = False, allow_final_symlink: bool = False,
) -> str:
    """Validate every component, including existing leaves, before following any links."""
    parts = validate_canonical_relpath(rel_path).split("/")
    root = Path(root_dir)
    check_windows_path(root)
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise NotADirectoryError(root)
    target = root
    for index, name in enumerate(parts):
        if isreserved(name):
            raise ValueError(f"Reserved Windows path component: {name!r}")
        target /= name
        is_last = index == len(parts) - 1
        allow_leaf_link = allow_final_symlink and is_last and target.is_symlink()
        if not allow_leaf_link and is_reparse_or_symlink(target):
            raise SymlinkEscapeError(f"Symlink or reparse point rejected: {name!r}")
        if not is_last or create_directory:
            if (allow_create_parents or create_directory) and not target.exists():
                target.mkdir(exist_ok=True)
                if is_reparse_or_symlink(target):
                    raise SymlinkEscapeError(f"Unsafe directory: {name!r}")
            if not target.is_dir() and target.exists():
                raise NotADirectoryError(target)
    if allow_final_symlink:
        parent_resolved = target.parent.resolve()
        if parent_resolved != root and not parent_resolved.is_relative_to(root):
            raise SymlinkEscapeError(f"Path escapes root: {rel_path!r}")
        return str(parent_resolved / target.name)
    resolved = target.resolve()
    if resolved == root or not resolved.is_relative_to(root):
        raise SymlinkEscapeError(f"Path escapes root: {rel_path!r}")
    return str(resolved)


def open_windows_file(
    root_dir: str, rel_path: str, *, flags: int = os.O_RDONLY, mode: int = 0o644,
    allow_create_parents: bool = False,
) -> int:
    target = resolve_windows_path(root_dir, rel_path, allow_create_parents=allow_create_parents)
    if os.path.isdir(target):
        raise IsADirectoryError(target)
    fd = os.open(target, flags | getattr(os, "O_BINARY", 0), mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("Expected a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


open_safe_path_fd = open_windows_file if os.name == "nt" else allowlist.open_safe_path_fd
