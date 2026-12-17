"""Best-effort batch Modrinth metadata and icon enrichment for installed mods/plugins."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from app.modules.plugin.infrastructure.providers.modrinth import ModrinthProvider
from app.modules.server.infrastructure.fs import FileSystem, local_fs

logger = logging.getLogger(__name__)

_ENRICHMENT_TTL_SECONDS: float = 300.0
_ERROR_NEGATIVE_TTL_SECONDS: float = 60.0
_MAX_CACHE_ENTRIES: int = 4096
_DEFAULT_TIMEOUT_SECONDS: float = 4.0
_SHA512_RE = re.compile(r"\A[0-9a-f]{128}\Z")
_SHA1_RE = re.compile(r"\A[0-9a-f]{40}\Z")

_HASH_CACHE: OrderedDict[str, tuple[float, EnrichedAddonMetadata | None]] = OrderedDict()
_PROJECT_CACHE: OrderedDict[str, tuple[float, EnrichedAddonMetadata | None]] = OrderedDict()


@dataclass(frozen=True)
class AddonEnrichmentInput:
    key: str
    sha512: str | None = None
    sha1: str | None = None
    project_id: str | None = None


@dataclass(frozen=True)
class EnrichedAddonMetadata:
    project_id: str
    version_id: str | None = None
    icon_url: str | None = None
    title: str | None = None
    description: str | None = None


def clear_enrichment_cache() -> None:
    """Clear the in-memory Modrinth icon/metadata enrichment TTL cache."""
    _HASH_CACHE.clear()
    _PROJECT_CACHE.clear()


def compute_file_hashes_sha512_sha1(
    path: str,
    fs: FileSystem | None = None,
) -> tuple[str, str] | None:
    """Return lowercase ``(sha512, sha1)`` hex digests for a file on disk, or ``None``."""
    target_fs = fs or local_fs
    try:
        if target_fs is local_fs and os.path.isfile(path):
            h512 = hashlib.sha512()
            h1 = hashlib.sha1()
            with open(path, "rb") as fh:
                while chunk := fh.read(65536):
                    h512.update(chunk)
                    h1.update(chunk)
            return h512.hexdigest(), h1.hexdigest()
        if not target_fs.exists(path):
            return None
        data = target_fs.read_binary(path)
        return hashlib.sha512(data).hexdigest(), hashlib.sha1(data).hexdigest()
    except OSError:
        return None


def _get_cached(
    cache: OrderedDict[str, tuple[float, EnrichedAddonMetadata | None]],
    key: str,
) -> tuple[bool, EnrichedAddonMetadata | None]:
    entry = cache.get(key)
    if entry is None:
        return False, None
    expires_at, val = entry
    if expires_at <= time.monotonic():
        cache.pop(key, None)
        return False, None
    cache.move_to_end(key)
    return True, val


def _set_cached(
    cache: OrderedDict[str, tuple[float, EnrichedAddonMetadata | None]],
    key: str,
    val: EnrichedAddonMetadata | None,
    *,
    ttl_seconds: float = _ENRICHMENT_TTL_SECONDS,
) -> None:
    cache[key] = (time.monotonic() + ttl_seconds, val)
    cache.move_to_end(key)
    while len(cache) > _MAX_CACHE_ENTRIES:
        cache.popitem(last=False)


def lookup_cached_modrinth_metadata(
    items: Sequence[AddonEnrichmentInput],
) -> tuple[dict[str, EnrichedAddonMetadata], list[AddonEnrichmentInput]]:
    """Split *items* into instant in-memory cache hits and uncached items needing network I/O.

    Negatively cached items (known unmatched hashes / missing projects / recent
    network failures within TTL) are omitted from both returned collections so
    callers do not re-hit Modrinth on every page load.
    """
    hits: dict[str, EnrichedAddonMetadata] = {}
    uncached: list[AddonEnrichmentInput] = []
    for item in items:
        norm_pid = (item.project_id or "").strip() or None
        norm_512 = (item.sha512 or "").strip().lower()
        norm_1 = (item.sha1 or "").strip().lower()
        if not _SHA512_RE.match(norm_512):
            norm_512 = ""
        if not _SHA1_RE.match(norm_1):
            norm_1 = ""

        if norm_pid:
            hit, cached_val = _get_cached(_PROJECT_CACHE, norm_pid)
            if hit:
                if cached_val is not None:
                    hits[item.key] = cached_val
                continue
            uncached.append(item)
            continue

        cache_digest = norm_512 or norm_1
        if not cache_digest:
            continue
        hit, cached_val = _get_cached(_HASH_CACHE, cache_digest)
        if hit:
            if cached_val is not None:
                hits[item.key] = cached_val
            continue
        uncached.append(item)

    return hits, uncached


async def _lookup_hashes(
    client: Any,
    hashes: Sequence[str],
    *,
    algorithm: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    if not hashes:
        return {}
    try:
        return await client.lookup_version_files_by_hashes(
            list(hashes),
            algorithm=algorithm,
            max_retries=0,
            timeout_seconds=timeout_seconds,
            wait_for_ratelimit=False,
        )
    except TypeError:
        return await client.lookup_version_files_by_hashes(
            list(hashes),
            algorithm=algorithm,
        )


async def _lookup_projects(
    client: Any,
    project_ids: Sequence[str],
    *,
    timeout_seconds: float,
) -> dict[str, Any]:
    if not project_ids:
        return {}
    try:
        return await client.get_projects_by_ids(
            list(project_ids),
            max_retries=0,
            timeout_seconds=timeout_seconds,
            wait_for_ratelimit=False,
        )
    except TypeError:
        return await client.get_projects_by_ids(list(project_ids))


async def batch_enrich_modrinth_metadata(
    items: Sequence[AddonEnrichmentInput],
    *,
    modrinth_client: Any | None = None,
    timeout_seconds: float = _DEFAULT_TIMEOUT_SECONDS,
    use_cache: bool = True,
) -> dict[str, EnrichedAddonMetadata]:
    """Batch-resolve Modrinth ``project_id`` and ``icon_url`` (plus title/description).

    Uses at most one ``POST /v2/version_files`` call (plus optional SHA-1 fallback)
    and one ``GET /v2/projects?ids=[...]`` call, degrading gracefully to ``{}``
    when Modrinth is offline, slow, or rate-limited.
    """
    if not items:
        return {}

    client = modrinth_client or ModrinthProvider()
    results: dict[str, EnrichedAddonMetadata] = {}
    need_hash_sha512: list[AddonEnrichmentInput] = []
    need_hash_sha1: list[AddonEnrichmentInput] = []
    known_pid_items: list[AddonEnrichmentInput] = []
    pending_project_ids: list[str] = []

    for item in items:
        norm_pid = (item.project_id or "").strip() or None
        norm_512 = (item.sha512 or "").strip().lower()
        norm_1 = (item.sha1 or "").strip().lower()
        if not _SHA512_RE.match(norm_512):
            norm_512 = ""
        if not _SHA1_RE.match(norm_1):
            norm_1 = ""

        if norm_pid:
            if use_cache:
                hit, cached_val = _get_cached(_PROJECT_CACHE, norm_pid)
                if hit:
                    if cached_val is not None:
                        results[item.key] = cached_val
                    continue
            known_pid_items.append(
                AddonEnrichmentInput(
                    key=item.key,
                    sha512=norm_512 or None,
                    sha1=norm_1 or None,
                    project_id=norm_pid,
                )
            )
            pending_project_ids.append(norm_pid)
            continue

        cache_digest = norm_512 or norm_1
        if use_cache and cache_digest:
            hit, cached_val = _get_cached(_HASH_CACHE, cache_digest)
            if hit:
                if cached_val is not None:
                    results[item.key] = cached_val
                continue

        if norm_512:
            need_hash_sha512.append(
                AddonEnrichmentInput(key=item.key, sha512=norm_512, sha1=norm_1 or None)
            )
        elif norm_1:
            need_hash_sha1.append(
                AddonEnrichmentInput(key=item.key, sha1=norm_1)
            )

    matched_versions_by_key: dict[str, tuple[str, str | None, str]] = {}
    try:
        if need_hash_sha512:
            sha512_list = list(dict.fromkeys(i.sha512 for i in need_hash_sha512 if i.sha512))
            by_512 = await _lookup_hashes(
                client, sha512_list, algorithm="sha512", timeout_seconds=timeout_seconds
            )
            for item in need_hash_sha512:
                rec = by_512.get(item.sha512 or "")
                pid = str(getattr(rec, "project_id", "") or "").strip() if rec else ""
                vid = str(getattr(rec, "version_id", "") or "").strip() or None if rec else None
                if pid:
                    matched_versions_by_key[item.key] = (pid, vid, item.sha512 or "")
                    pending_project_ids.append(pid)
                elif item.sha1:
                    need_hash_sha1.append(item)
                elif use_cache and item.sha512:
                    _set_cached(_HASH_CACHE, item.sha512, None)

        if need_hash_sha1:
            sha1_list = list(dict.fromkeys(i.sha1 for i in need_hash_sha1 if i.sha1))
            by_1 = await _lookup_hashes(
                client, sha1_list, algorithm="sha1", timeout_seconds=timeout_seconds
            )
            for item in need_hash_sha1:
                rec = by_1.get(item.sha1 or "")
                pid = str(getattr(rec, "project_id", "") or "").strip() if rec else ""
                vid = str(getattr(rec, "version_id", "") or "").strip() or None if rec else None
                digest_key = item.sha512 or item.sha1 or ""
                if pid:
                    matched_versions_by_key[item.key] = (pid, vid, digest_key)
                    pending_project_ids.append(pid)
                elif use_cache and digest_key:
                    _set_cached(_HASH_CACHE, digest_key, None)

        unique_pids = list(dict.fromkeys(pending_project_ids))
        projects_map = (
            await _lookup_projects(client, unique_pids, timeout_seconds=timeout_seconds)
            if unique_pids
            else {}
        )
    except Exception as exc:
        logger.debug(
            "Best-effort Modrinth icon enrichment skipped (%s: %s)", type(exc).__name__, exc
        )
        if use_cache:
            for item in known_pid_items:
                if item.project_id:
                    _set_cached(
                        _PROJECT_CACHE,
                        item.project_id,
                        None,
                        ttl_seconds=_ERROR_NEGATIVE_TTL_SECONDS,
                    )
            for item in (*need_hash_sha512, *need_hash_sha1):
                digest_key = item.sha512 or item.sha1 or ""
                if digest_key:
                    _set_cached(
                        _HASH_CACHE,
                        digest_key,
                        None,
                        ttl_seconds=_ERROR_NEGATIVE_TTL_SECONDS,
                    )
        return results

    for item in known_pid_items:
        pid = item.project_id or ""
        proj = projects_map.get(pid)
        if proj is None:
            if use_cache and pid:
                _set_cached(_PROJECT_CACHE, pid, None)
            continue
        meta = EnrichedAddonMetadata(
            project_id=pid,
            version_id=None,
            icon_url=(getattr(proj, "icon_url", "") or "").strip() or None,
            title=(getattr(proj, "title", "") or "").strip() or None,
            description=(getattr(proj, "description", "") or "").strip() or None,
        )
        results[item.key] = meta
        if use_cache:
            _set_cached(_PROJECT_CACHE, pid, meta)

    for key, (pid, vid, digest_key) in matched_versions_by_key.items():
        proj = projects_map.get(pid)
        meta = EnrichedAddonMetadata(
            project_id=pid,
            version_id=vid,
            icon_url=(getattr(proj, "icon_url", "") or "").strip() or None if proj else None,
            title=(getattr(proj, "title", "") or "").strip() or None if proj else None,
            description=(getattr(proj, "description", "") or "").strip() or None if proj else None,
        )
        results[key] = meta
        if use_cache:
            if digest_key:
                _set_cached(_HASH_CACHE, digest_key, meta)
            _set_cached(_PROJECT_CACHE, pid, meta)

    return results
