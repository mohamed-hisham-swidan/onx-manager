from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import subprocess
import sys
import threading

from app.core.identity import IDENTITY
from app.modules.health.domain.services import EnvironmentScanner
from app.modules.health.domain.value_objects import EnvironmentReport
from app.modules.server.infrastructure.providers import provider_factory

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.health.environment")


def _scan_environment_sync(
    server_id: str | None,
) -> tuple[list[str], float, float, bool, dict[str, bool], list[str]]:
    java_versions = _detect_java_versions()
    disk = _check_disk_space()
    memory = _check_memory()
    provider_ready, prereqs, errors = _check_provider_prerequisites(server_id)
    _get_load_average()
    return java_versions, disk, memory, provider_ready, prereqs, errors


class HostEnvironmentScanner(EnvironmentScanner):
    async def scan(self, server_id: str | None = None) -> EnvironmentReport:
        java_versions, disk, memory, provider_ready, prereqs, errors = await asyncio.to_thread(
            _scan_environment_sync, server_id
        )

        report = EnvironmentReport(
            java_versions=java_versions,
            available_disk_mb=disk,
            available_memory_mb=memory,
            provider_ready=provider_ready,
            prerequisites=prereqs,
            errors=errors,
        )

        if not report.is_capable:
            logger.warning("Environment scan: not fully capable (%d errors)", len(errors))

        return report


_JAVA_VERSIONS_CACHE: list[str] | None = None
_JAVA_VERSIONS_CACHE_LOCK = threading.Lock()


def _clear_java_versions_cache() -> None:
    global _JAVA_VERSIONS_CACHE
    with _JAVA_VERSIONS_CACHE_LOCK:
        _JAVA_VERSIONS_CACHE = None


def _detect_java_versions() -> list[str]:
    global _JAVA_VERSIONS_CACHE
    with _JAVA_VERSIONS_CACHE_LOCK:
        cached = _JAVA_VERSIONS_CACHE
    if cached is not None:
        return list(cached)
    versions = _probe_java_versions()
    with _JAVA_VERSIONS_CACHE_LOCK:
        _JAVA_VERSIONS_CACHE = list(versions)
    return versions


def _probe_java_versions() -> list[str]:
    versions: list[str] = []
    for cmd in ["java", "java17", "java21", "java8"]:
        try:
            result = subprocess.run(
                [cmd, "-version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            output = result.stderr or result.stdout
            match = re.search(r'(?:openjdk|java)\s+version\s+"([^"]+)"', output, re.IGNORECASE)
            if match:
                versions.append(f"{cmd}={match.group(1)}")
        except (FileNotFoundError, subprocess.TimeoutExpired, PermissionError):
            continue
    return versions


def _check_disk_space() -> float:
    try:
        root_path = os.path.abspath(".") if sys.platform == "win32" else "/"
        usage = shutil.disk_usage(root_path)
        return round(usage.free / (1024 * 1024), 2)
    except OSError:
        return 0.0


def _check_memory() -> float:
    try:
        if os.path.exists("/proc/meminfo"):
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        kb = float(line.split()[1])
                        return round(kb / 1024, 2)
    except (OSError, ValueError, IndexError):
        pass
    return 1024.0


def _check_provider_prerequisites(
    server_id: str | None = None,
) -> tuple[bool, dict[str, bool], list[str]]:
    prereqs: dict[str, bool] = {}
    errors: list[str] = []

    from app.modules.server.domain.value_objects import default_provider_for_platform

    prov_name = default_provider_for_platform()
    if prov_name == "docker":
        docker_ok = shutil.which("docker") is not None
        prereqs["docker"] = docker_ok
        if not docker_ok:
            errors.append("docker CLI not found in PATH")
        provider_ready = docker_ok
    elif sys.platform == "win32":
        cmd_ok = bool(shutil.which("cmd") or shutil.which("cmd.exe"))
        ps_ok = bool(shutil.which("powershell") or shutil.which("pwsh"))
        prereqs["cmd"] = cmd_ok
        prereqs["powershell"] = ps_ok
        if not cmd_ok:
            errors.append("cmd.exe not found in PATH")
        provider_ready = cmd_ok
    else:
        tmux_ok = shutil.which("tmux") is not None
        prereqs["tmux"] = tmux_ok
        if not tmux_ok:
            errors.append("tmux not found in PATH")
        provider_ready = tmux_ok

    if server_id:
        try:
            provider_factory.get(prov_name)
            prereqs[f"provider_{prov_name}"] = True
        except (ValueError, KeyError):
            prereqs[f"provider_{prov_name}"] = False
            errors.append(f"{prov_name} provider not registered")

    return provider_ready, prereqs, errors


def _get_load_average() -> float:
    try:
        if os.path.exists("/proc/loadavg"):
            with open("/proc/loadavg") as f:
                return float(f.read().split()[0])
    except (FileNotFoundError, PermissionError, OSError, IndexError, ValueError):
        pass
    return 0.0
