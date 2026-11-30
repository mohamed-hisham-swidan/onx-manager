"""Runtime resolution tests for the installer-provisioned ``cloudflared`` binary.

The installers place ``cloudflared`` in ``<repo>/.runtime/bin/`` so Cloudflare
tunnels work on fresh Windows/Linux/macOS hosts without editing system PATH.
"""

from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import app.modules.exposure.infrastructure.cloudflared as cloudflared_module
from app.modules.exposure.infrastructure.cloudflared import (
    CloudflaredSupervisor,
    resolve_cloudflared_binary,
)


def _write_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _bundled_path(repo_root: Path) -> Path:
    name = "cloudflared.exe" if cloudflared_module.is_windows() else "cloudflared"
    return repo_root / ".runtime" / "bin" / name


def test_resolves_bundled_binary_when_path_lookup_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = _write_executable(_bundled_path(tmp_path))
    monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

    assert resolve_cloudflared_binary(repo_root=tmp_path) == str(bundled)


def test_explicit_configured_path_wins_over_bundled_and_path_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_executable(_bundled_path(tmp_path))
    custom = _write_executable(tmp_path / "custom" / "cloudflared-custom")
    monkeypatch.setattr(
        cloudflared_module.shutil, "which", lambda _name: "/usr/bin/cloudflared"
    )

    assert resolve_cloudflared_binary(str(custom), repo_root=tmp_path) == str(custom)


def test_environment_override_is_honored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = _write_executable(tmp_path / "env" / "cloudflared-env")
    monkeypatch.setenv("ONX_CLOUDFLARED_PATH", str(custom))
    monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

    assert resolve_cloudflared_binary(repo_root=tmp_path) == str(custom)


def test_falls_back_to_path_lookup_when_no_override_or_bundled_binary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ONX_CLOUDFLARED_PATH", raising=False)
    monkeypatch.setattr(
        cloudflared_module.shutil, "which", lambda _name: "/opt/bin/cloudflared"
    )

    assert resolve_cloudflared_binary(repo_root=tmp_path) == "/opt/bin/cloudflared"


@pytest.mark.asyncio
async def test_supervisor_uses_bundled_binary_when_path_lookup_is_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = _write_executable(_bundled_path(tmp_path))
    monkeypatch.setattr(cloudflared_module, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

    supervisor = CloudflaredSupervisor()
    assert supervisor.is_installed() is True

    captured: list[tuple] = []

    def fake_create(*args, **_kwargs):
        captured.append(args)
        proc = AsyncMock()
        proc.pid = 4242
        proc.returncode = 0
        proc.stderr = None
        proc.stdout = None
        return proc

    with patch("asyncio.create_subprocess_exec", new=AsyncMock(side_effect=fake_create)):
        assert await supervisor._spawn_quick("http://127.0.0.1:8000") is True

    assert captured
    assert list(captured[0])[0] == str(bundled)


def test_non_executable_bundled_binary_is_ignored_on_posix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if os.name == "nt":
        pytest.skip("POSIX executable-bit semantics only")
    bundled = _bundled_path(tmp_path)
    bundled.parent.mkdir(parents=True, exist_ok=True)
    bundled.write_text("not executable", encoding="utf-8")
    bundled.chmod(0o644)
    monkeypatch.delenv("ONX_CLOUDFLARED_PATH", raising=False)
    monkeypatch.setattr(cloudflared_module.shutil, "which", lambda _name: None)

    assert resolve_cloudflared_binary(repo_root=tmp_path) is None
