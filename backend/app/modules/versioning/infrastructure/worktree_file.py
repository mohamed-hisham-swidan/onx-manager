import os
import re
import stat
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from app.core.allowlist import open_safe_path_fd
from app.core.exceptions import ValidationError
from app.modules.versioning.infrastructure.git_runner import GitRunner
from app.modules.versioning.infrastructure.secret_scanner import scan_bytes

_LIMIT = 256 * 1024
_BINARY = {".jar", ".gz", ".png", ".dat", ".mca", ".zip", ".bin", ".nbt", ".ogg"}
_SECRET = re.compile(
    r"password|passwd|\bpwd\b|secret|token|api[._ -]?key|private[._ -]?key|webhook|"
    r"(?:db|mysql|postgres|redis|database|smtp|rcon)[._ -]?(?:pass|pwd|user)|"
    r"jdbc:|://[^/\s]+@|authorization|bearer\s|\*\*\*REDACTED\*\*\*",
    re.I,
)


def read_worktree(root: Path, path: str) -> bytes | None:
    try:
        fd = open_safe_path_fd(str(root), path, flags=os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode):
                raise ValidationError("Expected a regular file", field="path")
            if meta.st_size > _LIMIT:
                return None
            data = stream.read(_LIMIT + 1)
            return data if len(data) <= _LIMIT else None
    except (OSError, ValueError) as exc:
        raise ValidationError("Cannot safely read worktree file", field="path") from exc


def read_blob(runner: GitRunner, sha: str, path: str, limit: int = _LIMIT) -> str | None:
    spec = f"{sha}:{path}"
    size = runner.run("cat-file", "-s", spec)
    if int(size.stdout) > limit:
        return None
    return runner.run("cat-file", "blob", spec).stdout


def _masked(lines: list[str]) -> set[int]:
    """Scan both complete sides so hunk boundaries cannot split a private key."""
    hidden = set()
    pem = continued = False
    block_indent = None
    for index, line in enumerate(lines):
        indent = len(line) - len(line.lstrip())
        if block_indent is not None and line.strip() and indent <= block_indent:
            block_indent = None
        if "-----BEGIN " in line and "PRIVATE KEY" in line:
            pem = True
        if (
            pem
            or continued
            or block_indent is not None
            or _SECRET.search(line)
            or scan_bytes("line.txt", line.encode())
        ):
            hidden.add(index)
            if line.rstrip().endswith((":", "|", ">", "|-", ">-")):
                block_indent = indent
            continued = line.rstrip().endswith("\\")
        if "-----END " in line and "PRIVATE KEY" in line:
            pem = False
    return hidden


def file_preview(runner: GitRunner, root: Path, sha: str, path: str, status: str) -> dict[str, Any]:
    lines: list[dict[str, Any]] = []
    result = {
        "path": path,
        "status": status,
        "is_binary": False,
        "truncated": False,
        "redacted_lines": 0,
        "additions": 0,
        "deletions": 0,
        "lines": lines,
    }
    current = root
    for part in path.split("/"):
        current /= part
        if current.is_symlink():
            raise ValidationError("Symlinks are not allowed", field="path")
    if current.suffix.lower() in _BINARY:
        result["is_binary"] = True
        return result
    raw = b"" if status == "deleted" else read_worktree(root, path)
    base = "" if status == "added" else read_blob(runner, sha, path)
    if raw is None or base is None:
        result["truncated"] = True
        return result
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        result["is_binary"] = True
        return result
    if "\0" in text or "\0" in base or "\ufffd" in base:
        result["is_binary"] = True
        return result
    old, new = base.splitlines(keepends=True), text.splitlines(keepends=True)
    left, right = _masked(old), _masked(new)
    matcher = SequenceMatcher(None, old, new)
    for group in matcher.get_grouped_opcodes(3):
        _, a, _, b, _ = group[0]
        _, _, end_a, _, end_b = group[-1]
        if len(lines) < 400:
            start_a = a + int(end_a > a)
            start_b = b + int(end_b > b)
            lines.append(
                {
                    "type": "hunk",
                    "old_line": None,
                    "new_line": None,
                    "content": f"@@ -{start_a},{end_a - a} +{start_b},{end_b - b} @@",
                }
            )
        for tag, i, j, k, m in group:
            if tag != "equal":
                result["deletions"] += j - i
                result["additions"] += m - k
            for kind, start, stop in (("remove", i, j), ("add", k, m)):
                if tag == "equal":
                    if kind == "add":
                        continue
                    kind = "context"
                for n in range(start, stop):
                    if len(lines) >= 400:
                        result["truncated"] = True
                        break
                    x = None if kind == "add" else n
                    y = None if kind == "remove" else (k + n - i if kind == "context" else n)
                    content = new[n] if kind == "add" else old[n]
                    if x in left or y in right:
                        content = "[REDACTED]"
                        result["redacted_lines"] += 1
                    lines.append(
                        {
                            "type": kind,
                            "old_line": None if x is None else x + 1,
                            "new_line": None if y is None else y + 1,
                            "content": content.rstrip("\r\n"),
                        }
                    )
    return result
