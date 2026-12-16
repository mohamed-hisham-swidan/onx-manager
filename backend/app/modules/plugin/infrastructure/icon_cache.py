"""Persistent offline disk + bounded in-memory LRU cache for remote addon icons."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import logging
import os
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path

import aiohttp

from app.core.host_state import check_not_symlink_or_reparse, resolve_host_state_layout
from app.core.http_client import get_http_client
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    encode_safe_raster_icon_data_url,
)

logger = logging.getLogger(__name__)

_MAX_MEMORY_ENTRIES = 2048
_NEGATIVE_CACHE_TTL_SECONDS = 300.0
_DEFAULT_MAX_BYTES = 131_072
_DEFAULT_TIMEOUT_SECONDS = 3.0
_ALLOWED_ICON_HOSTS = frozenset(
    {
        "cdn.modrinth.com",
        "mediafilez.forgecdn.net",
        "edge.forgecdn.net",
    }
)

_ICON_MEMORY_CACHE: OrderedDict[str, str] = OrderedDict()
_ICON_NEGATIVE_CACHE: OrderedDict[str, float] = OrderedDict()
_ICON_MEMORY_LOCK = threading.Lock()


def clear_icon_cache(*, clear_memory: bool = True) -> None:
    """Clear the in-memory icon LRU and negative TTL caches (primarily for tests)."""
    if clear_memory:
        with _ICON_MEMORY_LOCK:
            _ICON_MEMORY_CACHE.clear()
            _ICON_NEGATIVE_CACHE.clear()


def is_icon_negatively_cached(key: str) -> bool:
    """Return True if *key* recently failed remote fetch and is within its negative TTL."""
    norm = (key or "").strip()
    if not norm:
        return False
    now = time.monotonic()
    with _ICON_MEMORY_LOCK:
        expires_at = _ICON_NEGATIVE_CACHE.get(norm)
        if expires_at is None:
            return False
        if expires_at <= now:
            _ICON_NEGATIVE_CACHE.pop(norm, None)
            return False
        _ICON_NEGATIVE_CACHE.move_to_end(norm)
        return True


def _mark_icon_negative(
    keys: Sequence[str],
    *,
    ttl_seconds: float = _NEGATIVE_CACHE_TTL_SECONDS,
) -> None:
    expires_at = time.monotonic() + ttl_seconds
    with _ICON_MEMORY_LOCK:
        for raw_key in keys:
            norm = (raw_key or "").strip()
            if not norm:
                continue
            _ICON_NEGATIVE_CACHE[norm] = expires_at
            _ICON_NEGATIVE_CACHE.move_to_end(norm)
            while len(_ICON_NEGATIVE_CACHE) > _MAX_MEMORY_ENTRIES:
                _ICON_NEGATIVE_CACHE.popitem(last=False)


def _resolve_icon_cache_dir(cache_dir: Path | None = None) -> Path | None:
    if cache_dir is not None:
        return cache_dir
    try:
        layout = resolve_host_state_layout()
        return layout.root / "icon-cache"
    except Exception:
        return None


def _key_digest(cache_key: str) -> str:
    return hashlib.sha256(cache_key.encode("utf-8")).hexdigest()


def _lru_get(key: str) -> str | None:
    with _ICON_MEMORY_LOCK:
        val = _ICON_MEMORY_CACHE.get(key)
        if val is not None:
            _ICON_MEMORY_CACHE.move_to_end(key)
        return val


def _lru_put(key: str, value: str) -> None:
    with _ICON_MEMORY_LOCK:
        _ICON_MEMORY_CACHE[key] = value
        _ICON_MEMORY_CACHE.move_to_end(key)
        while len(_ICON_MEMORY_CACHE) > _MAX_MEMORY_ENTRIES:
            _ICON_MEMORY_CACHE.popitem(last=False)


def _is_allowlisted_icon_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    stripped = url.strip()
    if not stripped or any(c.isspace() for c in stripped):
        return False
    try:
        parsed = urllib.parse.urlsplit(stripped)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    if parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    return host in _ALLOWED_ICON_HOSTS


def _atomic_write_icon_file(dest: Path, raw: bytes) -> None:
    if dest.is_symlink():
        return
    base = dest.parent
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp-icon-", suffix=".bin", dir=str(base))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _persist_icon_bytes(
    cache_keys: Sequence[str],
    raw: bytes,
    *,
    cache_dir: Path | None = None,
) -> None:
    base = _resolve_icon_cache_dir(cache_dir)
    if base is None:
        return
    try:
        check_not_symlink_or_reparse(base)
        base.mkdir(parents=True, exist_ok=True)
        check_not_symlink_or_reparse(base)
    except Exception:
        return

    for key in dict.fromkeys(k.strip() for k in cache_keys if k and k.strip()):
        dest = base / f"{_key_digest(key)}.bin"
        try:
            _atomic_write_icon_file(dest, raw)
        except Exception as exc:
            logger.debug("Failed writing cached icon '%s': %s", dest.name, exc)


def _decode_data_url_bytes(data_url: str) -> bytes | None:
    if not data_url.startswith("data:") or ";base64," not in data_url:
        return None
    try:
        _, b64_part = data_url.split(";base64,", 1)
        return base64.b64decode(b64_part, validate=True)
    except Exception:
        return None


def get_cached_icon_data_url(
    cache_key: str,
    *,
    cache_dir: Path | None = None,
    max_bytes: int = _DEFAULT_MAX_BYTES,
) -> str | None:
    """Return a validated ``data:`` URI from memory LRU or disk cache, else ``None``."""
    norm_key = (cache_key or "").strip()
    if not norm_key:
        return None

    mem_hit = _lru_get(norm_key)
    if mem_hit is not None:
        return mem_hit

    base = _resolve_icon_cache_dir(cache_dir)
    if base is None:
        return None

    disk_path = base / f"{_key_digest(norm_key)}.bin"
    try:
        if disk_path.is_symlink() or not disk_path.is_file():
            return None
        size = disk_path.stat().st_size
        if size <= 0 or size > max_bytes:
            return None
        with disk_path.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None

    if len(raw) > max_bytes:
        return None

    data_url = encode_safe_raster_icon_data_url(raw, max_bytes=max_bytes)
    if data_url is None:
        return None

    _lru_put(norm_key, data_url)
    return data_url


async def fetch_and_cache_remote_icon(
    url: str,
    *,
    cache_keys: list[str],
    max_bytes: int = _DEFAULT_MAX_BYTES,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    session: aiohttp.ClientSession | None = None,
    cache_dir: Path | None = None,
) -> str | None:
    """Fetch an allowlisted remote icon, validate raster bytes, and persist to disk cache."""
    norm_url = (url or "").strip()
    if not norm_url:
        return None

    keys = list(dict.fromkeys(k.strip() for k in cache_keys if k and k.strip()))
    if not keys:
        keys = [f"url:{norm_url}"]

    # Check cache first under any supplied key
    for key in keys:
        cached = get_cached_icon_data_url(key, cache_dir=cache_dir, max_bytes=max_bytes)
        if cached is not None:
            for other in keys:
                if other != key:
                    _lru_put(other, cached)
            missing_disk_keys = [
                other
                for other in keys
                if other != key
                and (base := _resolve_icon_cache_dir(cache_dir)) is not None
                and not (base / f"{_key_digest(other)}.bin").is_file()
            ]
            if missing_disk_keys:
                raw_bytes = _decode_data_url_bytes(cached)
                if raw_bytes is not None:
                    _persist_icon_bytes(missing_disk_keys, raw_bytes, cache_dir=cache_dir)
            return cached

    if is_icon_negatively_cached(f"url:{norm_url}") or is_icon_negatively_cached(norm_url):
        return None

    if not _is_allowlisted_icon_url(norm_url):
        _mark_icon_negative([f"url:{norm_url}", norm_url])
        return None

    try:
        http_session = session or get_http_client()
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        async with http_session.get(
            norm_url,
            timeout=timeout,
            max_redirects=3,
        ) as resp:
            if resp.status != 200:
                _mark_icon_negative([f"url:{norm_url}", norm_url])
                return None
            if not _is_allowlisted_icon_url(str(resp.url)):
                _mark_icon_negative([f"url:{norm_url}", norm_url])
                return None
            content_length = resp.headers.get("Content-Length")
            if content_length:
                with contextlib.suppress(ValueError):
                    if int(content_length) > max_bytes:
                        _mark_icon_negative([f"url:{norm_url}", norm_url])
                        return None

            chunks: list[bytes] = []
            total = 0
            async for chunk in resp.content.iter_chunked(16384):
                total += len(chunk)
                if total > max_bytes:
                    _mark_icon_negative([f"url:{norm_url}", norm_url])
                    return None
                chunks.append(chunk)
            raw = b"".join(chunks)
    except Exception as exc:
        logger.debug("Remote icon fetch skipped (%s: %s)", type(exc).__name__, exc)
        _mark_icon_negative([f"url:{norm_url}", norm_url])
        return None

    data_url = encode_safe_raster_icon_data_url(raw, max_bytes=max_bytes)
    if data_url is None:
        _mark_icon_negative([f"url:{norm_url}", norm_url])
        return None

    _persist_icon_bytes(keys, raw, cache_dir=cache_dir)
    for key in keys:
        _lru_put(key, data_url)
    with _ICON_MEMORY_LOCK:
        _ICON_NEGATIVE_CACHE.pop(f"url:{norm_url}", None)
        _ICON_NEGATIVE_CACHE.pop(norm_url, None)
    return data_url


async def cache_remote_icons_bounded(
    items: Sequence[tuple[str, list[str]]],
    *,
    max_concurrency: int = 8,
    max_bytes: int = _DEFAULT_MAX_BYTES,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    session: aiohttp.ClientSession | None = None,
    cache_dir: Path | None = None,
) -> dict[str, str]:
    """Fetch and cache multiple remote icons with bounded concurrency.

    ``items`` is a sequence of ``(url, cache_keys)`` pairs. Returns a mapping of
    ``url -> data_url`` for every icon that validated and cached cleanly.
    """
    if not items:
        return {}

    merged: dict[str, list[str]] = {}
    for url, cache_keys in items:
        norm_url = (url or "").strip()
        if not norm_url:
            continue
        bucket = merged.setdefault(norm_url, [f"url:{norm_url}"])
        for k in cache_keys:
            nk = (k or "").strip()
            if nk and nk not in bucket:
                bucket.append(nk)

    if not merged:
        return {}

    sem = asyncio.Semaphore(max(1, max_concurrency))

    async def _worker(url: str, keys: list[str]) -> tuple[str, str | None]:
        async with sem:
            data_url = await fetch_and_cache_remote_icon(
                url,
                cache_keys=keys,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
                session=session,
                cache_dir=cache_dir,
            )
            return url, data_url

    pairs = await asyncio.gather(*(_worker(u, ks) for u, ks in merged.items()))
    return {url: data_url for url, data_url in pairs if data_url is not None}
