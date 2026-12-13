"""Normative download host allow-list and hardened streaming downloader.

The initial URL and every manually followed redirect hop are validated against
the 19-host normative allow-list. ``*.githubusercontent.com`` asset hosts are
accepted only when reached by redirect from a validated GitHub release download
URL. HTTPS, no userinfo, port 443, IDNA normalization, and literal IPv4/IPv6
rejection are enforced for every hop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import logging
import os
import re
import socket
import tempfile
from collections import deque
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import aiohttp
from yarl import URL

from app.core.exceptions import (
    CorruptedDownloadError,
    DownloadError,
    UntrustedDownloadHostError,
)
from app.core.http_client import get_http_client
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas

MAX_REDIRECT_HOPS = 5
DEFAULT_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_METADATA_DOWNLOAD_TIMEOUT = 180.0
MAX_FILE_DOWNLOAD_TIMEOUT = 1800
_READ_TIMEOUT = 30.0
_STREAM_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(
    total=None,  # The asyncio deadline can be adjusted when response headers arrive.
    connect=15,
    sock_connect=15,
    sock_read=_READ_TIMEOUT,
    ceil_threshold=float("inf"),
)
logger = logging.getLogger(__name__)

ROLLING_SPEED_WINDOW_SECONDS = 4.0
_STALL_WINDOW_SECONDS = 10.0
_STALL_MIN_BYTES = 8192
_RESUME_BACKOFF_BASE_SECONDS = 0.5


class _StalledDownloadError(Exception):
    """Internal signal: the transfer stalled and may be resumed."""


class _RangeRestartDownloadError(Exception):
    """Internal signal: the resumed range did not match; restart cleanly."""


class RollingSpeedTracker:
    """Throughput over a recent sliding window instead of a lifetime average.

    Samples are ``(timestamp, bytes_done)`` pairs. ``speed_bps`` drops to
    ``0`` once no progress has been recorded inside the window, so a stalled
    transfer reports zero instead of a decaying fake average.
    """

    def __init__(self, window_seconds: float = ROLLING_SPEED_WINDOW_SECONDS) -> None:
        self._window = max(0.001, float(window_seconds))
        self._samples: deque[tuple[float, int]] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self._window
        for index, (sample_at, _done) in enumerate(self._samples):
            if sample_at >= cutoff:
                for _ in range(index):
                    self._samples.popleft()
                return
        # Every sample is older than the window: keep only the newest so the
        # measured speed falls to zero until fresh progress arrives.
        while len(self._samples) > 1:
            self._samples.popleft()

    def record(self, now: float, bytes_done: int) -> None:
        if self._samples and now < self._samples[-1][0]:
            self._samples.clear()
        self._samples.append((float(now), int(bytes_done)))
        self._prune(float(now))

    def speed_bps(self, now: float) -> float:
        self._prune(float(now))
        if len(self._samples) < 2:
            return 0.0
        oldest_at, oldest_done = self._samples[0]
        _, newest_done = self._samples[-1]
        elapsed = float(now) - oldest_at
        if elapsed <= 0:
            return 0.0
        gained = newest_done - oldest_done
        if gained <= 0:
            return 0.0
        return gained / elapsed

    def reset(self) -> None:
        self._samples.clear()


def _download_budget(size: int | None) -> int:
    if size is None:
        return MAX_FILE_DOWNLOAD_TIMEOUT
    return min(MAX_FILE_DOWNLOAD_TIMEOUT, max(300, ceil(size / (40 * 1024))))

DEFAULT_ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "cdn.modrinth.com",
        "edge.forgecdn.net",
        "mediafilez.forgecdn.net",
        "media.forgecdn.net",
        "maven.fabricmc.net",
        "meta.fabricmc.net",
        "maven.quiltmc.org",
        "meta.quiltmc.org",
        "maven.neoforged.net",
        "maven.minecraftforge.net",
        "fill.papermc.io",
        "fill-data.papermc.io",
        "api.purpurmc.org",
        "piston-meta.mojang.com",
        "piston-data.mojang.com",
        "libraries.minecraft.net",
    }
)

GITHUB_RELEASE_HOST = "github.com"
GITHUB_RELEASE_DOWNLOAD_PATH_RE = re.compile(
    r"\A/[^/]+/[^/]+/releases/download/[^/]+/[^/]+\Z"
)
GITHUB_REDIRECT_ASSET_HOSTS: frozenset[str] = frozenset(
    {
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
)
ALL_NORMATIVE_DOWNLOAD_HOSTS = (
    DEFAULT_ALLOWED_DOWNLOAD_HOSTS | {GITHUB_RELEASE_HOST} | GITHUB_REDIRECT_ASSET_HOSTS
)

_FORBIDDEN_HOST_CHARS = frozenset("*:/@?#")
_CONTROL_CHARS = frozenset(chr(code) for code in range(0x20)) | {"\x7f"}
_ENCODED_TRICKS = ("%2e", "%2f", "%5c", "%00")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})


@dataclass(frozen=True)
class ValidatedDownloadUrl:
    url: str
    host: str
    is_github_release_origin: bool = False


@dataclass(frozen=True)
class VerifiedDownloadResult:
    sha256: str
    sha512: str
    sha1: str
    size: int
    final_url: str
    redirect_count: int


def normalize_allowed_host(raw_host: str) -> str:
    """Normalize and validate a DNS hostname; reject IP literals and tricks."""
    if not isinstance(raw_host, str) or not raw_host:
        raise UntrustedDownloadHostError(str(raw_host)[:128], "invalid_host")
    if any(ch in _CONTROL_CHARS or ch.isspace() for ch in raw_host):
        raise UntrustedDownloadHostError(raw_host, "host_contains_whitespace_or_control")
    if any(ch in _FORBIDDEN_HOST_CHARS for ch in raw_host):
        raise UntrustedDownloadHostError(raw_host, "host_contains_forbidden_character")
    if raw_host.startswith("[") or raw_host.endswith("]") or raw_host in (".", ".."):
        raise UntrustedDownloadHostError(raw_host, "invalid_host")

    host = raw_host[:-1] if raw_host.endswith(".") else raw_host
    if not host or host.endswith("."):
        raise UntrustedDownloadHostError(raw_host, "invalid_host")
    if any(not label for label in host.split(".")):
        raise UntrustedDownloadHostError(raw_host, "invalid_host")

    try:
        host = host.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise UntrustedDownloadHostError(raw_host, "host_idna_invalid") from exc

    if ":" in host:
        raise UntrustedDownloadHostError(host, "ip_literal_rejected")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise UntrustedDownloadHostError(host, "ip_literal_rejected")

    try:
        socket.inet_aton(host)
    except OSError:
        pass
    else:
        raise UntrustedDownloadHostError(host, "ip_literal_rejected")

    if host.split(".")[-1].isdigit():
        raise UntrustedDownloadHostError(host, "numeric_host_rejected")

    return host


def resolve_download_ip(host: str) -> str:
    """Reject mixed public/private answers, including mapped IPv4 and multicast."""
    try:
        records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        if not records:
            raise UntrustedDownloadHostError(host, "dns_empty")
        for record in records:
            ip = ipaddress.ip_address(record[4][0])
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if (
                not ip.is_global or ip.is_multicast or ip.is_reserved
                or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)
            ):
                raise UntrustedDownloadHostError(host, "non_public_address")
        return records[0][4][0]
    except (OSError, ValueError) as exc:
        raise UntrustedDownloadHostError(host, "dns_resolution_failed") from exc


def _normalize_extra_hosts(extra_allowed_hosts: Iterable[str]) -> frozenset[str]:
    return frozenset(normalize_allowed_host(host) for host in extra_allowed_hosts)


def _has_dot_segment(path: str) -> bool:
    return any(segment in (".", "..") for segment in path.split("/"))


def validate_download_url(
    url: str,
    *,
    extra_allowed_hosts: Iterable[str] = (),
    from_github_release: bool = False,
) -> ValidatedDownloadUrl:
    extra_hosts = _normalize_extra_hosts(extra_allowed_hosts)
    validated = _validate_url(url, extra_allowed_hosts=extra_hosts,
                              from_github_release=from_github_release)
    if validated.host in extra_hosts:
        resolve_download_ip(validated.host)
    return validated


def _validate_url(
    url: str,
    *,
    extra_allowed_hosts: Iterable[str] = (),
    from_github_release: bool = False,
) -> ValidatedDownloadUrl:
    """Validate a URL against the normative download allow-list."""
    if not isinstance(url, str) or not url:
        raise UntrustedDownloadHostError("", "invalid_url")
    if any(ch in _CONTROL_CHARS for ch in url):
        raise UntrustedDownloadHostError("", "url_contains_control_character")

    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise UntrustedDownloadHostError("", "malformed_url") from exc

    if parsed.scheme.lower() != "https":
        raise UntrustedDownloadHostError(parsed.hostname or "", "https_required")
    if parsed.username is not None or parsed.password is not None:
        raise UntrustedDownloadHostError(parsed.hostname or "", "userinfo_rejected")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UntrustedDownloadHostError(parsed.hostname or "", "invalid_port") from exc
    if port not in (None, 443):
        raise UntrustedDownloadHostError(parsed.hostname or "", "port_not_allowed")
    if not parsed.hostname:
        raise UntrustedDownloadHostError("", "missing_host")

    host = normalize_allowed_host(parsed.hostname)
    extra_hosts = extra_allowed_hosts
    lower_path = parsed.path.lower()

    if host in DEFAULT_ALLOWED_DOWNLOAD_HOSTS or host in extra_hosts:
        return ValidatedDownloadUrl(url=url, host=host, is_github_release_origin=False)

    if host == GITHUB_RELEASE_HOST:
        if any(trick in lower_path for trick in _ENCODED_TRICKS) or _has_dot_segment(
            parsed.path
        ):
            raise UntrustedDownloadHostError(host, "github_path_not_release_download")
        if not GITHUB_RELEASE_DOWNLOAD_PATH_RE.match(parsed.path):
            raise UntrustedDownloadHostError(host, "github_path_not_release_download")
        return ValidatedDownloadUrl(url=url, host=host, is_github_release_origin=True)

    if host in GITHUB_REDIRECT_ASSET_HOSTS:
        if not from_github_release:
            raise UntrustedDownloadHostError(
                host, "github_asset_host_requires_release_redirect"
            )
        return ValidatedDownloadUrl(url=url, host=host, is_github_release_origin=True)

    raise UntrustedDownloadHostError(host, "host_not_in_allowlist")


async def _emit_progress(
    on_progress: Callable[..., Any] | None,
    done: int,
    total: int | None,
    *,
    status: str = "downloading",
    retry_attempt: int = 0,
) -> None:
    if on_progress is None:
        return
    with contextlib.suppress(Exception):
        try:
            maybe = on_progress(done, total, status=status, retry_attempt=retry_attempt)
        except TypeError:
            maybe = on_progress(done, total)
        if asyncio.iscoroutine(maybe):
            await maybe


def _deadline_expired(deadline: asyncio.Timeout | None) -> bool:
    if deadline is None:
        return False
    with contextlib.suppress(Exception):
        return bool(deadline.expired())
    return False


def _parse_content_range(value: str | None) -> tuple[int | None, int | None]:
    """Parse a Content-Range header into (start, total)."""
    if not value:
        return None, None
    text = str(value).strip()
    if not text.lower().startswith("bytes "):
        return None, None
    range_part, _, total_part = text[6:].partition("/")
    start_text, _, _ = range_part.partition("-")
    start: int | None = None
    total: int | None = None
    with contextlib.suppress(ValueError):
        start = int(start_text.strip())
    if total_part.strip() != "*":
        with contextlib.suppress(ValueError):
            parsed_total = int(total_part.strip())
            if parsed_total > 0:
                total = parsed_total
    return start, total


async def _stream_download(
    url: str,
    *,
    write_chunk: Callable[[bytes], Any],
    extra_allowed_hosts: Iterable[str],
    max_bytes: int,
    max_redirects: int,
    expected_size: int | None,
    expected_sha512: str | None,
    expected_sha1: str | None,
    expected_sha256: str | None,
    client: aiohttp.ClientSession | None,
    on_progress: Callable[[int, int | None], Any] | None = None,
    deadline: asyncio.Timeout | None = None,
    started_at: float = 0,
    latest_deadline: float = float("inf"),
    max_resume_retries: int = 0,
    reset_writer: Callable[[], Any] | None = None,
    stall_window_seconds: float | None = None,
    stall_min_bytes: int | None = None,
) -> VerifiedDownloadResult:
    effective_max = min(max_bytes, expected_size) if expected_size is not None else max_bytes
    session = client or get_http_client()
    extra_hosts = _normalize_extra_hosts(extra_allowed_hosts)
    resume_enabled = reset_writer is not None and max_resume_retries > 0
    attempts = (max(0, int(max_resume_retries)) + 1) if resume_enabled else 1
    stall_window = (
        float(stall_window_seconds) if stall_window_seconds is not None else _STALL_WINDOW_SECONDS
    )
    stall_min = int(stall_min_bytes) if stall_min_bytes is not None else _STALL_MIN_BYTES

    sha256 = hashlib.sha256()
    sha512 = hashlib.sha512()
    sha1 = hashlib.sha1()
    size = 0

    def _reset_state() -> None:
        nonlocal sha256, sha512, sha1, size
        sha256 = hashlib.sha256()
        sha512 = hashlib.sha512()
        sha1 = hashlib.sha1()
        size = 0

    async def _reset_writer() -> None:
        assert reset_writer is not None
        maybe = reset_writer()
        if asyncio.iscoroutine(maybe):
            await maybe

    for attempt in range(attempts):
        current_url = url
        from_github_release = False
        redirect_count = 0
        total_bytes: int | None = expected_size
        try:
            while True:
                validated = _validate_url(
                    current_url,
                    extra_allowed_hosts=extra_hosts,
                    from_github_release=from_github_release,
                )
                address = await asyncio.to_thread(resolve_download_ip, validated.host)
                pinned_url = str(URL(current_url, encoded=True).with_host(address))
                try:
                    headers = {"Host": validated.host}
                    if size > 0:
                        headers["Range"] = f"bytes={size}-"
                    async with session.get(
                        pinned_url, headers=headers, server_hostname=validated.host,
                        timeout=_STREAM_DOWNLOAD_TIMEOUT, allow_redirects=False,
                    ) as resp:
                        status = int(resp.status)
                        if status in _REDIRECT_STATUSES:
                            if redirect_count >= max_redirects:
                                raise DownloadError(current_url, status, "Too many redirects")
                            location = resp.headers.get("Location") or resp.headers.get(
                                "location"
                            )
                            if not location:
                                raise DownloadError(
                                    current_url, status, "Redirect missing Location"
                                )
                            current_url = urljoin(current_url, str(location))
                            from_github_release = validated.is_github_release_origin
                            redirect_count += 1
                            continue
                        headers = getattr(resp, "headers", {}) or {}
                        if status == 206 and size > 0:
                            range_start, range_total = _parse_content_range(
                                headers.get("Content-Range") or headers.get("content-range")
                            )
                            if range_start is not None and range_start != size:
                                raise _RangeRestartDownloadError
                            if range_total is not None:
                                total_bytes = range_total
                            elif total_bytes is None:
                                raw_rem = headers.get("Content-Length")
                                with contextlib.suppress(ValueError, TypeError):
                                    total_bytes = size + int(raw_rem)  # type: ignore[arg-type]
                        elif status == 416 and size > 0:
                            if expected_size is not None and size == expected_size:
                                pass
                            else:
                                raise _RangeRestartDownloadError
                        elif status == 200:
                            if size > 0:
                                if not resume_enabled:
                                    raise DownloadError(
                                        current_url,
                                        0,
                                        "Server ignored the requested range",
                                    )
                                await _reset_writer()
                                _reset_state()
                            total_bytes = expected_size
                            raw_cl = headers.get("Content-Length")
                            if total_bytes is None and raw_cl is not None:
                                with contextlib.suppress(ValueError, TypeError):
                                    parsed_cl = int(raw_cl)
                                    if parsed_cl > 0:
                                        total_bytes = parsed_cl
                        elif status == 206 and size == 0:
                            total_bytes = expected_size
                            raw_cl = headers.get("Content-Length")
                            if total_bytes is None and raw_cl is not None:
                                with contextlib.suppress(ValueError, TypeError):
                                    parsed_cl = int(raw_cl)
                                    if parsed_cl > 0:
                                        total_bytes = parsed_cl
                        else:
                            raise DownloadError(current_url, status)

                        if (
                            status != 416
                            and deadline is not None
                            and total_bytes is not None
                        ):
                            deadline.reschedule(
                                min(
                                    latest_deadline,
                                    started_at + _download_budget(total_bytes),
                                )
                            )
                        await _emit_progress(
                            on_progress,
                            size,
                            total_bytes,
                            status="downloading",
                            retry_attempt=attempt,
                        )
                        loop = asyncio.get_running_loop()
                        last_progress_at = loop.time()
                        window_start_at = last_progress_at
                        window_start_size = size
                        while status != 416:
                            try:
                                async with asyncio.timeout(_READ_TIMEOUT):
                                    chunk = await resp.content.read(65536)
                            except TimeoutError as exc:
                                raise _StalledDownloadError from exc
                            if not chunk:
                                break
                            if not isinstance(chunk, (bytes, bytearray)):
                                raise DownloadError(
                                    current_url, 0, "Invalid response body chunk"
                                )
                            size += len(chunk)
                            if size > effective_max:
                                raise CorruptedDownloadError(
                                    current_url,
                                    "download exceeds the maximum allowed size",
                                )
                            sha256.update(chunk)
                            sha512.update(chunk)
                            sha1.update(chunk)
                            write_chunk(bytes(chunk))
                            now_mono = loop.time()
                            if resume_enabled and now_mono - window_start_at >= stall_window:
                                gained = size - window_start_size
                                complete = total_bytes is not None and size >= total_bytes
                                if gained < stall_min and not complete:
                                    raise _StalledDownloadError
                                window_start_at = now_mono
                                window_start_size = size
                            if now_mono - last_progress_at >= 0.4:
                                last_progress_at = now_mono
                                await _emit_progress(
                                    on_progress,
                                    size,
                                    total_bytes,
                                    status="downloading",
                                    retry_attempt=attempt,
                                )
                        await _emit_progress(
                            on_progress,
                            size,
                            total_bytes or size,
                            status="downloading",
                            retry_attempt=attempt,
                        )
                    break
                except (DownloadError, CorruptedDownloadError, _RangeRestartDownloadError):
                    raise
                except _StalledDownloadError:
                    raise
                except TimeoutError as exc:
                    if resume_enabled and not _deadline_expired(deadline):
                        raise _StalledDownloadError from exc
                    raise DownloadError(
                        current_url, 0, "Connection or response read timed out"
                    ) from exc
                except (aiohttp.ClientError, OSError) as exc:
                    if resume_enabled and not _deadline_expired(deadline):
                        raise _StalledDownloadError from exc
                    raise DownloadError(current_url, 0, str(exc)[:200]) from exc
        except _StalledDownloadError as exc:
            if attempt + 1 >= attempts or _deadline_expired(deadline):
                raise DownloadError(
                    current_url, 0, "Connection or response read timed out"
                ) from exc
            await _emit_progress(
                on_progress,
                size,
                total_bytes,
                status="stalled",
                retry_attempt=attempt + 1,
            )
            await _emit_progress(
                on_progress,
                size,
                total_bytes,
                status="retrying",
                retry_attempt=attempt + 1,
            )
            await asyncio.sleep(_RESUME_BACKOFF_BASE_SECONDS * (2**attempt))
            continue
        except _RangeRestartDownloadError as exc:
            if attempt + 1 >= attempts or _deadline_expired(deadline):
                raise DownloadError(
                    current_url, 0, "Connection timed out while resuming download"
                ) from exc
            await _reset_writer()
            _reset_state()
            await _emit_progress(
                on_progress,
                size,
                total_bytes,
                status="retrying",
                retry_attempt=attempt + 1,
            )
            await asyncio.sleep(_RESUME_BACKOFF_BASE_SECONDS * (2**attempt))
            continue

        digest256 = sha256.hexdigest()
        digest512 = sha512.hexdigest()
        digest1 = sha1.hexdigest()
        if expected_size is not None and size != expected_size:
            raise CorruptedDownloadError(
                current_url, f"size mismatch: expected {expected_size}, got {size}"
            )
        if expected_sha512 is not None and digest512 != expected_sha512.lower():
            raise CorruptedDownloadError(current_url, "sha512 mismatch")
        if expected_sha1 is not None and digest1 != expected_sha1.lower():
            raise CorruptedDownloadError(current_url, "sha1 mismatch")
        if expected_sha256 is not None and digest256 != expected_sha256.lower():
            raise CorruptedDownloadError(current_url, "sha256 mismatch")
        return VerifiedDownloadResult(
            sha256=digest256,
            sha512=digest512,
            sha1=digest1,
            size=size,
            final_url=current_url,
            redirect_count=redirect_count,
        )
    raise DownloadError(url, 0, "Connection or response read timed out")  # pragma: no cover


def _commit_download_to_cas(
    cas: ArtifactCas,
    tmp_path: Path,
    result: VerifiedDownloadResult,
    url: str,
) -> str:
    digest = cas.put_file(tmp_path)
    if digest != result.sha256:
        raise CorruptedDownloadError(url, "CAS digest mismatch")
    if hasattr(cas, "record_secondary_hashes"):
        with contextlib.suppress(Exception):
            cas.record_secondary_hashes(
                digest,
                sha512=result.sha512,
                sha1=result.sha1,
            )
    return digest


async def download_verified_to_cas(
    url: str,
    cas: ArtifactCas,
    *,
    fallback_urls: Sequence[str] = (),
    expected_size: int | None = None,
    expected_sha512: str | None = None,
    expected_sha1: str | None = None,
    expected_sha256: str | None = None,
    extra_allowed_hosts: Iterable[str] = (),
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    max_redirects: int = MAX_REDIRECT_HOPS,
    max_retries: int = 3,
    client: aiohttp.ClientSession | None = None,
    on_progress: Callable[[int, int | None], Any] | None = None,
) -> VerifiedDownloadResult:
    """Try verified mirrors in order, then back off and retry transient failures."""
    tmp_dir = Path(cas.root) / ".tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix="download-", suffix=".part", dir=tmp_dir)
    tmp_path = Path(tmp_name)
    pending = list(dict.fromkeys((url, *fallback_urls)))
    attempts = max(1, int(max_retries))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + MAX_FILE_DOWNLOAD_TIMEOUT
    last_error: DownloadError | None = None
    try:
        with os.fdopen(fd, "wb") as handle:
            result: VerifiedDownloadResult | None = None
            for attempt in range(attempts):
                retry_urls: list[str] = []
                for mirror in pending:
                    handle.seek(0)
                    handle.truncate(0)
                    # Each mirror gets its size-based allowance, within the shared hard cap.
                    started_at = loop.time()
                    if started_at >= deadline:
                        break
                    try:
                        mirror_deadline = min(
                            deadline, started_at + _download_budget(expected_size)
                        )
                        async with asyncio.timeout_at(mirror_deadline) as transfer_deadline:
                            result = await _stream_download(
                                mirror,
                                write_chunk=handle.write,
                                extra_allowed_hosts=extra_allowed_hosts,
                                max_bytes=max_bytes,
                                max_redirects=max_redirects,
                                expected_size=expected_size,
                                expected_sha512=expected_sha512,
                                expected_sha1=expected_sha1,
                                expected_sha256=expected_sha256,
                                client=client,
                                on_progress=on_progress,
                                deadline=transfer_deadline,
                                started_at=started_at,
                                latest_deadline=deadline,
                            )
                    except TimeoutError:
                        last_error = DownloadError(mirror, 0, "File download timed out")
                        retry_urls.append(mirror)
                    except DownloadError as exc:
                        last_error = exc
                        if exc.status in (0, 429) or 500 <= exc.status < 600:
                            retry_urls.append(mirror)
                    else:
                        break
                if result is not None:
                    break
                if not retry_urls or attempt + 1 == attempts:
                    break
                backoff = 0.5 * (2**attempt)
                if loop.time() + backoff >= deadline:
                    break
                await asyncio.sleep(backoff)
                pending = retry_urls
            if result is None:
                if last_error is None:
                    last_error = DownloadError(url, 0, "File download timed out")
                logger.warning("Download failed for %s: %s", last_error.url, last_error.details)
                raise last_error
        # CAS fsyncs its own copy. Don't let cancellation unlink the source
        # while a background thread is still publishing it.
        commit = asyncio.create_task(
            asyncio.to_thread(_commit_download_to_cas, cas, tmp_path, result, url)
        )
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                await commit
            raise
        return result
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp_path.unlink()


async def download_modrinth_archive(
    url: str,
    path: Path,
    *,
    expected_size: int | None,
    expected_sha1: str | None,
    expected_sha512: str | None,
    max_bytes: int,
    client: aiohttp.ClientSession | None = None,
    on_progress: Callable[[int, int | None], Any] | None = None,
) -> None:
    """Stream a full archive into a private staging path owned by the caller."""
    host = (urlsplit(url).hostname or "").lower()
    if host != "modrinth.com" and not host.endswith(".modrinth.com"):
        raise UntrustedDownloadHostError(host, "not_a_modrinth_host")
    started_at = asyncio.get_running_loop().time()
    try:
        async with asyncio.timeout_at(started_at + _download_budget(expected_size)) as deadline:
            with path.open("xb") as archive:

                def _reset_archive() -> None:
                    archive.flush()
                    archive.seek(0)
                    archive.truncate(0)
                    archive.seek(0)

                await _stream_download(
                    url,
                    write_chunk=archive.write,
                    extra_allowed_hosts=(),
                    max_bytes=min(max_bytes, DEFAULT_MAX_DOWNLOAD_BYTES),
                    max_redirects=MAX_REDIRECT_HOPS,
                    expected_size=expected_size,
                    expected_sha512=expected_sha512,
                    expected_sha1=expected_sha1,
                    expected_sha256=None,
                    client=client,
                    on_progress=on_progress,
                    deadline=deadline,
                    started_at=started_at,
                    max_resume_retries=3,
                    reset_writer=_reset_archive,
                )
    except TimeoutError as exc:
        logger.warning("Archive download timed out for %s", url)
        raise DownloadError(url, 0, "Archive download timed out") from exc
    except DownloadError as exc:
        logger.warning("Archive download failed for %s: %s", exc.url, exc.details)
        raise


async def download_verified_bytes(
    url: str,
    *,
    expected_size: int | None = None,
    expected_sha512: str | None = None,
    expected_sha1: str | None = None,
    expected_sha256: str | None = None,
    extra_allowed_hosts: Iterable[str] = (),
    max_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
    total_timeout: float = _METADATA_DOWNLOAD_TIMEOUT,
    max_redirects: int = MAX_REDIRECT_HOPS,
    client: aiohttp.ClientSession | None = None,
) -> tuple[bytes, VerifiedDownloadResult]:
    """In-memory variant used for small metadata artifacts and tests."""
    buffer = bytearray()
    try:
        async with asyncio.timeout(total_timeout):
            result = await _stream_download(
                url,
                write_chunk=buffer.extend,
                extra_allowed_hosts=extra_allowed_hosts,
                max_bytes=max_bytes,
                max_redirects=max_redirects,
                expected_size=expected_size,
                expected_sha512=expected_sha512,
                expected_sha1=expected_sha1,
                expected_sha256=expected_sha256,
                client=client,
                max_resume_retries=3,
                reset_writer=buffer.clear,
            )
    except TimeoutError as exc:
        raise DownloadError(url, 0, "Download timed out") from exc
    return bytes(buffer), result


__all__ = [
    "ALL_NORMATIVE_DOWNLOAD_HOSTS",
    "DEFAULT_ALLOWED_DOWNLOAD_HOSTS",
    "DEFAULT_MAX_DOWNLOAD_BYTES",
    "GITHUB_REDIRECT_ASSET_HOSTS",
    "GITHUB_RELEASE_DOWNLOAD_PATH_RE",
    "GITHUB_RELEASE_HOST",
    "MAX_FILE_DOWNLOAD_TIMEOUT",
    "MAX_REDIRECT_HOPS",
    "ROLLING_SPEED_WINDOW_SECONDS",
    "RollingSpeedTracker",
    "ValidatedDownloadUrl",
    "VerifiedDownloadResult",
    "download_modrinth_archive",
    "download_verified_bytes",
    "download_verified_to_cas",
    "normalize_allowed_host",
    "validate_download_url",
]
