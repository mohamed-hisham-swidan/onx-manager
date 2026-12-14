"""Shared signal detection layer for server boot readiness and test containers.

Pure DB-free functions and async polling loop unifying:
1. Log marker inspection (e.g. "Done (").
2. Container / process liveness probes.
3. Crash correlation and mod blaming via PatternCrashAnalyzer.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import re
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.modules.health.infrastructure.crash_analyzer import PatternCrashAnalyzer

logger = logging.getLogger(__name__)

DEFAULT_BOOT_MARKERS: tuple[str, ...] = ("Done (",)
ANSI_ESCAPE_RE: re.Pattern[str] = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
DONE_BOOT_LINE_PATTERN = (
    r"^(?!.*\[modloading-worker\b).*?\bINFO\b\]?(?:\s*\[[^\]]*\])*[^\S\r\n]*:?[^\S\r\n]+"
    r"Done \([0-9.,]+s\)!(?:[^\S\r\n]+For help, type [\"']?help[\"']?)?"
)
DONE_BOOT_LINE_RE: re.Pattern[str] = re.compile(
    DONE_BOOT_LINE_PATTERN, re.MULTILINE
)
_RFC3339_RE: re.Pattern[str] = re.compile(
    r"^(?P<head>\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2})(?:\.(?P<frac>\d+))?"
    r"(?P<tz>Z|[+-]\d{2}:?\d{2})$"
)
_RFC3339_LINE_PREFIX_RE: re.Pattern[str] = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))(?:\s|$)"
)

_WORLD_UPGRADE_ERROR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\bFailed\s+to\s+(?:read|load|upgrade|save|write|parse|decode)\s+chunk\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bError\s+(?:upgrading|reading|loading|saving|writing|converting)\s+chunk\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bChunk\b[^\r\n]*\b(?:corrupt(?:ed)?|invalid|malformed|truncated)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:Corrupt(?:ed)?|Skipping\s+corrupt|Regenerating\s+corrupt)\s+(?:chunk|region|nbt)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bRegionFile\b[^\r\n]*\b(?:invalid|corrupt(?:ed)?|error|failed|truncated|out\s+of\s+bounds)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:Failed\s+to\s+read|Error\s+reading|Corrupt(?:ed)?|Invalid)\s+region(?:\s+file)?\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:WorldUpdater|WorldUpgrader)\b[^\r\n]*\b(?:ERROR|FATAL|Exception|Failed|Error\s+upgrading|corrupt(?:ed)?)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:DataFixer|DFU)\b[^\r\n]*\b(?:Exception|Error|Failed|corrupt(?:ed)?|invalid)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:ReportedException|EOFException|ZipException|IOException)\b[^\r\n]*\b(?:chunk|region|nbt|level\.dat|\.mca)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:Invalid|Corrupt(?:ed)?|Failed\s+to\s+(?:read|parse|load))\s+NBT\b",
        re.IGNORECASE,
    ),
)

_WORLD_UPDATER_STARTED_RE: re.Pattern[str] = re.compile(
    r"\b(?:Upgrading\s+all\s+chunks|Counting\s+chunks|All\s+chunks\s+are\s+up\s+to\s+date|"
    r"Finished\s+upgrading|WorldUpdater|WorldUpgrader)\b",
    re.IGNORECASE,
)

_WORLD_UPDATER_COMPLETED_RE: re.Pattern[str] = re.compile(
    r"\b(?:All\s+chunks\s+are\s+up\s+to\s+date|Finished\s+upgrading)\b",
    re.IGNORECASE,
)


def scan_world_upgrade_errors(lines: str | list[str]) -> list[str]:
    """Scan Minecraft/loader log lines for genuine chunk, region, DFU, or NBT corruption errors.

    Ignores benign WorldUpdater progress lines (e.g. ``Counting chunks``,
    ``100% completed``, ``All chunks are up to date``).
    """
    raw_lines = lines if isinstance(lines, list) else str(lines).splitlines()
    matches: list[str] = []
    for raw in raw_lines:
        cleaned = strip_ansi_codes(str(raw)).strip()
        if not cleaned:
            continue
        if any(pattern.search(cleaned) for pattern in _WORLD_UPGRADE_ERROR_PATTERNS):
            matches.append(cleaned)
    return matches


def has_world_upgrade_started(lines: str | list[str]) -> bool:
    """Return True if logs show WorldUpdater/WorldUpgrader started processing chunks."""
    raw_lines = lines if isinstance(lines, list) else str(lines).splitlines()
    for raw in raw_lines:
        cleaned = strip_ansi_codes(str(raw))
        if _WORLD_UPDATER_STARTED_RE.search(cleaned):
            return True
    return False


def has_world_upgrade_completion(lines: str | list[str]) -> bool:
    """Return True if WorldUpdater completed or boot reached Done with zero chunk errors."""
    if scan_world_upgrade_errors(lines):
        return False
    raw_lines = lines if isinstance(lines, list) else str(lines).splitlines()
    for raw in raw_lines:
        cleaned = strip_ansi_codes(str(raw))
        if _WORLD_UPDATER_COMPLETED_RE.search(cleaned):
            return True
    return matches_boot_done_regex(raw_lines)


def parse_rfc3339_timestamp(raw: str | None) -> datetime | None:
    """Parse an RFC3339 / ISO8601 timestamp (including Docker nanosecond precision) to UTC."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    m = _RFC3339_RE.match(cleaned)
    if not m:
        return None
    head = m.group("head").replace(" ", "T")
    frac = m.group("frac")
    tz = m.group("tz")
    if frac:
        frac_us = frac[:6].ljust(6, "0")
        iso = f"{head}.{frac_us}"
    else:
        iso = head
    if tz == "Z":
        iso += "+00:00"
    elif len(tz) == 5 and ":" not in tz:
        iso += f"{tz[:3]}:{tz[3:]}"
    else:
        iso += tz
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    if dt.year <= 1:
        return None
    return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def format_rfc3339_utc(dt: datetime) -> str:
    """Format a datetime as an RFC3339 UTC string suitable for ``docker logs --since``."""
    utc_dt = dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def filter_lines_since(
    log_content: str | list[str],
    since: datetime | None,
    *,
    require_timestamp: bool = False,
) -> list[str]:
    """Filter log lines so any RFC3339-timestamped line strictly before *since* is excluded.

    When *require_timestamp* is True (used for disk fallback logs), lines without
    a parseable RFC3339 timestamp prefix are also rejected so bare file ``mtime``
    can never pass a stale previous-boot log line.
    """
    lines = log_content if isinstance(log_content, list) else log_content.splitlines()
    if since is None:
        return list(lines)
    since_utc = since.astimezone(UTC) if since.tzinfo is not None else since.replace(tzinfo=UTC)
    kept: list[str] = []
    for line in lines:
        cleaned = strip_ansi_codes(line)
        m = _RFC3339_LINE_PREFIX_RE.match(cleaned)
        if m:
            line_ts = parse_rfc3339_timestamp(m.group("ts"))
            if line_ts is not None:
                if line_ts >= since_utc:
                    kept.append(line)
                continue
        if not require_timestamp:
            kept.append(line)
    return kept


def strip_ansi_codes(text: str) -> str:
    """Remove ANSI escape sequences from a log string."""
    return ANSI_ESCAPE_RE.sub("", text)


@dataclass(frozen=True)
class BootSignalResult:
    """Result of boot signal polling."""

    passed: bool
    failure_reason: str | None = None
    blamed_mod: str | None = None
    elapsed_seconds: float = 0.0
    logs: list[str] = field(default_factory=list)


def matches_boot_done_regex(log_content: str | list[str]) -> bool:
    """Return True if *log_content* matches the cross-loader boot readiness regex."""
    if isinstance(log_content, list):
        return any(bool(DONE_BOOT_LINE_RE.search(strip_ansi_codes(line))) for line in log_content)
    return bool(DONE_BOOT_LINE_RE.search(strip_ansi_codes(log_content)))


def check_log_markers(
    log_content: str | list[str],
    markers: tuple[str, ...] = DEFAULT_BOOT_MARKERS,
    *,
    use_strict_done_regex: bool = False,
) -> bool:
    """Check whether expected boot completion markers appear in log content."""
    if use_strict_done_regex:
        return matches_boot_done_regex(log_content)
    if markers == DEFAULT_BOOT_MARKERS and matches_boot_done_regex(log_content):
        return True
    if isinstance(log_content, list):
        for line in log_content:
            cleaned = strip_ansi_codes(line)
            for marker in markers:
                if marker in cleaned:
                    return True
        return False

    cleaned_content = strip_ansi_codes(log_content)
    return any(marker in cleaned_content for marker in markers)


def _mtime_at_or_after(path: Path, since: datetime | None) -> bool:
    """Return True when *path* was modified at/after *since* (or no cutoff)."""
    if since is None:
        return True
    try:
        return path.stat().st_mtime >= since.timestamp()
    except OSError:
        return False


def check_crash_reports(
    crash_dir: Path | str,
    *,
    since: datetime | None = None,
) -> tuple[bool, str | None, str | None]:
    """Check for crash reports in the specified directory.

    When *since* is supplied only reports modified at/after that timestamp are
    considered, so a pre-refresh crash report cannot fail a new refresh.

    Returns:
        (has_crashed, failure_reason, blamed_mod)
    """
    path = Path(crash_dir)
    if not path.exists() or not path.is_dir():
        return False, None, None

    crash_files = sorted(
        file for file in path.glob("crash-*.txt") if _mtime_at_or_after(file, since)
    )
    if not crash_files:
        return False, None, None

    latest_crash = crash_files[-1]
    try:
        content = latest_crash.read_text(encoding="utf-8", errors="replace")
        analyzer = PatternCrashAnalyzer()
        analysis = analyzer.analyze_crash_content(content)
        blamed = analysis.blamed_mod or "Unknown mod"
        failure_reason = (
            f"Server crashed during boot. Blamed mod: {blamed} "
            f"({analysis.failure_code.value})"
        )
        return True, failure_reason, analysis.blamed_mod
    except Exception:
        failure_reason = f"Server crashed during boot: {latest_crash.name}"
        return True, failure_reason, None


async def check_container_liveness(container_name: str, timeout: float = 5.0) -> bool:
    """Check if a Docker container is running via `docker inspect`."""
    if not container_name:
        return False
    try:
        res = await asyncio.to_thread(
            subprocess.run,
            [
                "docker",
                "inspect",
                "-f",
                "{{.State.Running}}",
                container_name,
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return res.returncode == 0 and "true" in res.stdout.lower()
    except Exception as exc:
        logger.debug("Failed container liveness check for %s: %s", container_name, exc)
        return False


async def check_pid_liveness(pid: int) -> bool:
    """Check if an OS process PID is alive."""
    if pid <= 0:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:
        import os

        try:
            os.kill(pid, 0)
            return True
        except (OSError, ProcessLookupError):
            return False


async def poll_boot_signals(
    timeout: float,
    poll_interval: float = 0.5,
    markers: tuple[str, ...] = DEFAULT_BOOT_MARKERS,
    container_name: str | None = None,
    liveness_check: Callable[[], Awaitable[bool]] | None = None,
    crash_dir: Path | str | None = None,
    log_path: Path | str | None = None,
    get_logs: Callable[[], Awaitable[str | list[str]]] | None = None,
    on_log: Callable[[str], None] | None = None,
    log_since: datetime | None = None,
    get_logs_since: Callable[[datetime], Awaitable[str | list[str]]] | None = None,
    *,
    use_strict_done_regex: bool = False,
    strict_stdout_only: bool = False,
) -> BootSignalResult:
    """Poll for server boot completion using the crash / liveness / marker signal triple.

    When *log_since* is supplied, pre-refresh crash reports and a stale
    ``logs/latest.log`` (mtime older than the cutoff) are ignored, and
    *get_logs_since* is used to fetch only container log lines produced after
    the refresh started (for Docker this maps to ``docker logs --since``).

    Exits early when:
    - Crash report detected -> returns passed=False with blamed mod / failure reason.
    - Container or process dies -> returns passed=False with unexpected termination reason.
    - Expected log marker (e.g. 'Done (') appears in logs -> returns passed=True.
    - Timeout expires -> returns passed=False with timeout reason.
    """
    recorded_logs: list[str] = []

    def _log(msg: str) -> None:
        recorded_logs.append(msg)
        if on_log:
            import contextlib

            with contextlib.suppress(Exception):
                on_log(msg)

    _log(
        f"[BOOT-GATE] Waiting up to {timeout:.0f}s for server boot "
        f"(polling for {markers})..."
    )

    loop = asyncio.get_event_loop()
    start_time = loop.time()

    while True:
        # 1. Crash correlation check
        if crash_dir is not None:
            crashed, failure_reason, blamed_mod = check_crash_reports(
                crash_dir, since=log_since
            )
            if crashed:
                _log(f"[BOOT-GATE] {failure_reason}")
                elapsed = loop.time() - start_time
                return BootSignalResult(
                    passed=False,
                    failure_reason=failure_reason,
                    blamed_mod=blamed_mod,
                    elapsed_seconds=elapsed,
                    logs=recorded_logs,
                )

        # 2. Liveness probe check
        is_alive = True
        if liveness_check is not None:
            try:
                is_alive = await liveness_check()
            except Exception:
                is_alive = False
        elif container_name:
            is_alive = await check_container_liveness(container_name)

        if not is_alive:
            fail_reason = (
                "Server process or container terminated unexpectedly before completing boot"
            )
            _log(f"[BOOT-GATE] {fail_reason}")
            elapsed = loop.time() - start_time
            return BootSignalResult(
                passed=False,
                failure_reason=fail_reason,
                elapsed_seconds=elapsed,
                logs=recorded_logs,
            )

        # 3. Log marker check
        # First check log_path if present on disk (skipped when strict_stdout_only=True).
        strict_regex = use_strict_done_regex or strict_stdout_only
        marker_found = False
        if not strict_stdout_only and log_path is not None:
            p = Path(log_path)
            if p.exists() and p.is_file() and _mtime_at_or_after(p, log_since):
                try:
                    content = p.read_text(encoding="utf-8", errors="replace")
                    if check_log_markers(
                        content, markers, use_strict_done_regex=strict_regex
                    ):
                        marker_found = True
                except Exception as read_err:
                    logger.debug("Error reading log file %s: %s", log_path, read_err)

        # Fallback or additional check via logs callable. A since-aware callable
        # is preferred so pre-refresh container lines cannot satisfy the marker;
        # when a cutoff is required, never fall back to unfiltered logs.
        dynamic_logs: str | list[str] | None = None
        if not marker_found and log_since is not None:
            if get_logs_since is not None:
                try:
                    dynamic_logs = await get_logs_since(log_since)
                except Exception as get_err:
                    logger.debug("Error retrieving since-filtered logs: %s", get_err)
        elif not marker_found and not strict_stdout_only and get_logs is not None:
            try:
                dynamic_logs = await get_logs()
            except Exception as get_err:
                logger.debug("Error retrieving dynamic logs: %s", get_err)
        if dynamic_logs is not None:
            if strict_stdout_only:
                marker_found = matches_boot_done_regex(dynamic_logs)
            else:
                marker_found = check_log_markers(
                    dynamic_logs, markers, use_strict_done_regex=strict_regex
                )

        if marker_found:
            _log("[BOOT-GATE] Server boot confirmed (expected marker found in logs).")
            elapsed = loop.time() - start_time
            return BootSignalResult(
                passed=True,
                elapsed_seconds=elapsed,
                logs=recorded_logs,
            )

        # 4. Timeout check
        elapsed = loop.time() - start_time
        if elapsed >= timeout:
            markers_label = ", ".join(repr(m) for m in markers)
            fail_reason = (
                f"Server did not complete boot within {timeout:.0f}s "
                f"(no {markers_label} found in logs)"
            )
            _log(f"[BOOT-GATE] Timeout: {fail_reason}")
            return BootSignalResult(
                passed=False,
                failure_reason=fail_reason,
                elapsed_seconds=elapsed,
                logs=recorded_logs,
            )

        await asyncio.sleep(poll_interval)


def resolve_boot_cutoff(server: Any) -> datetime | None:
    """Resolve a conservative UTC cutoff timestamp for the current boot attempt."""
    runtime = getattr(server, "runtime", None)
    raw_start = getattr(runtime, "start_time", None) if runtime is not None else None
    if isinstance(raw_start, (int, float)) and raw_start > 0:
        with contextlib.suppress(OSError, OverflowError, ValueError):
            # start_time is already floored to integer seconds of the container/process
            # launch time; never subtract extra seconds that could reach back into a
            # previous boot during a quick restart.
            return datetime.fromtimestamp(float(raw_start), tz=UTC)

    updated_at = getattr(server, "updated_at", None)
    if isinstance(updated_at, datetime):
        dt = updated_at if updated_at.tzinfo is not None else updated_at.replace(tzinfo=UTC)
        return dt - timedelta(seconds=5)
    return None


async def check_runtime_boot_readiness(
    *,
    provider: Any = None,
    handle: Any = None,
    server_dir: str | Path | None = None,
    host: str = "127.0.0.1",
    port: int | None = None,
    since: datetime | None = None,
    slp_timeout: float = 1.5,
) -> bool:
    """Return True only when genuine boot-ready evidence exists.

    Checks:
    1. Provider console logs (scoped with ``since`` / Docker ``StartedAt``) against
       ``DONE_BOOT_LINE_RE``.
    2. For non-Docker providers only: ``<server_dir>/logs/latest.log`` with line-level
       timestamp validation after *since* (never bare file ``mtime``).
    3. Live Minecraft Server List Ping (SLP) probe on ``host:port``.
    """
    is_docker = getattr(provider, "provider_type", "") == "docker"
    effective_since = since

    if is_docker and handle is not None:
        get_started_at = getattr(provider, "get_container_started_at", None)
        container_ref = getattr(handle, "external_id", "") or ""
        if callable(get_started_at) and container_ref:
            try:
                started_res = get_started_at(container_ref)
                if inspect.isawaitable(started_res):
                    started_res = await started_res
                if isinstance(started_res, datetime):
                    started_utc = (
                        started_res.astimezone(UTC)
                        if started_res.tzinfo is not None
                        else started_res.replace(tzinfo=UTC)
                    )
                    if effective_since is None or started_utc > effective_since:
                        effective_since = started_utc
            except Exception as exc:
                logger.debug("Failed to inspect Docker StartedAt for %s: %s", container_ref, exc)

    if provider is not None and handle is not None:
        console_fn = getattr(provider, "console", None)
        if callable(console_fn):
            try:
                accepts_since = False
                with contextlib.suppress(TypeError, ValueError):
                    sig = inspect.signature(console_fn)
                    accepts_since = "since" in sig.parameters or any(
                        p.kind == inspect.Parameter.VAR_KEYWORD
                        for p in sig.parameters.values()
                    )
                if accepts_since and effective_since is not None:
                    raw_logs = console_fn(handle, tail=200, since=effective_since)
                else:
                    raw_logs = console_fn(handle, tail=200)
                if inspect.isawaitable(raw_logs):
                    raw_logs = await raw_logs
                if isinstance(raw_logs, (str, list)):
                    filtered_logs = filter_lines_since(raw_logs, effective_since)
                    if matches_boot_done_regex(filtered_logs):
                        return True
            except Exception as exc:
                logger.debug("Boot readiness console check failed: %s", exc)

    if not is_docker and server_dir and effective_since is not None:
        log_path = Path(server_dir) / "logs" / "latest.log"
        if log_path.is_file() and _mtime_at_or_after(log_path, effective_since):
            try:
                content = log_path.read_text(encoding="utf-8", errors="replace")
                filtered = filter_lines_since(
                    content, effective_since, require_timestamp=True
                )
                if matches_boot_done_regex(filtered):
                    return True
            except Exception as exc:
                logger.debug("Boot readiness latest.log check failed: %s", exc)

    if port is not None and isinstance(port, int) and not isinstance(port, bool) and port > 0:
        from app.modules.versioning.infrastructure.mc_slp import probe_minecraft_slp

        probe_host = (host or "").strip()
        if not probe_host or probe_host in ("0.0.0.0", "::", "*"):
            probe_host = "127.0.0.1"
        try:
            slp_res = await probe_minecraft_slp(
                probe_host,
                port,
                timeout_seconds=slp_timeout,
            )
            if slp_res.reachable:
                return True
        except Exception as exc:
            logger.debug("Boot readiness SLP probe failed on %s:%s: %s", probe_host, port, exc)

    return False
