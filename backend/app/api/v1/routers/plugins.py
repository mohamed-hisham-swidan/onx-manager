import asyncio
import contextlib
import os
import threading
from collections import OrderedDict
from collections.abc import Sequence
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile

from app.api.deps import (
    get_command_bus,
    get_event_bus,
    get_query_bus,
    require_server_permission,
)
from app.api.errors import check_command_result
from app.api.v1.schemas.plugin import (
    InstallModrinthPluginRequest,
    InstallModrinthPluginResponse,
    PluginFileResponse,
    PluginResponse,
    PluginSearchResultResponse,
    PluginSearchResultsResponse,
    PluginVersionResponse,
    PluginVersionsResponse,
    ToggleModStateRequest,
)
from app.core.command_bus import CommandBus
from app.core.config import AppSettings
from app.core.event_bus import EventBus
from app.core.exceptions import (
    DownloadError,
    MCSError,
    NotFoundError,
    RateLimitExceeded,
    ValidationError,
)
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.plugin.application import (
    DisablePluginCommand,
    EnablePluginCommand,
    GetPluginQuery,
    InstallModrinthPluginCommand,
    ListPluginsQuery,
    ReconcilePluginsCommand,
    ToggleModStateCommand,
    UninstallPluginCommand,
    UploadModCommand,
)
from app.modules.plugin.application.branch_plugins import (
    install_branch_modrinth_plugin,
    list_branch_plugins,
    remove_branch_plugin,
    toggle_branch_plugin,
    upload_branch_addon,
)
from app.modules.plugin.application.services.modrinth_enrichment import (
    AddonEnrichmentInput,
    batch_enrich_modrinth_metadata,
    lookup_cached_modrinth_metadata,
)
from app.modules.plugin.application.services.version_selector import select_best_version
from app.modules.plugin.infrastructure.addon_fs import get_addon_dir_name
from app.modules.plugin.infrastructure.icon_cache import (
    cache_remote_icons_bounded,
    get_cached_icon_data_url,
    is_icon_negatively_cached,
)
from app.modules.plugin.infrastructure.jar_metadata_parser import parse_jar_metadata
from app.modules.plugin.infrastructure.providers import build_plugin_catalog_provider
from app.modules.plugin.infrastructure.providers.base import PluginVersionInfo
from app.modules.server.application.queries.get_server import GetServerQuery
from app.modules.server.domain.value_objects import ServerMode
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.shared.value_objects import ServerId

router = APIRouter(prefix="/api/v1/servers/{server_id}/plugins", tags=["plugins"])

__all__ = ["router"]


def _to_version_response(v: PluginVersionInfo) -> PluginVersionResponse:
    return PluginVersionResponse(
        version_id=v.version_id,
        project_id=v.project_id,
        name=v.name,
        version_number=v.version_number,
        game_versions=v.game_versions,
        loaders=v.loaders,
        files=[PluginFileResponse(**f.__dict__) for f in v.files],
        dependencies=v.dependencies,
        required_dependencies=list(getattr(v, "required_dependencies", []) or []),
        changelog=getattr(v, "changelog", None),
        date_published=v.date_published,
        version_type=getattr(v, "version_type", "release") or "release",
    )


def _translate_provider_download_error(exc: DownloadError, *, not_found_msg: str) -> None:
    if exc.status == 404:
        raise NotFoundError(not_found_msg) from exc
    if exc.status == 400:
        raise ValidationError(str(exc)) from exc
    if exc.status == 429:
        retry_after = exc.details.get("retry_after") or exc.details.get("ratelimit_reset") or 60
        raise RateLimitExceeded(
            message="Upstream marketplace rate limit exceeded",
            details={"retry_after": retry_after},
        ) from exc
    raise exc


async def _load_server_aggregate(server_id: str):
    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        return await repo.get(ServerId(server_id))


_SIMPLE_JAR_ICON_CACHE_MAX = 2048
_SIMPLE_JAR_ICON_CACHE: OrderedDict[tuple[str, int, int, str], str | None] = OrderedDict()
_SIMPLE_JAR_ICON_CACHE_LOCK = threading.Lock()
_SIMPLE_RECONCILE_SIGNATURES: dict[str, tuple[Any, ...]] = {}
_SIMPLE_RECONCILE_LOCK = threading.Lock()
_INTERNAL_PLUGIN_KEYS = ("_sha256", "_sha512", "_sha1")
_INLINE_ENRICHMENT_BUDGET_SECONDS = 0.05
_BRANCH_ENRICHMENT_TASKS: dict[
    tuple[str, str], asyncio.Task[tuple[dict[str, Any], dict[str, str]]]
] = {}
_SIMPLE_ENRICHMENT_TASKS: dict[str, asyncio.Task[Any]] = {}
_SIMPLE_ICON_TASKS: dict[str, asyncio.Task[dict[str, str]]] = {}


def invalidate_simple_reconcile_cache(server_id: str | None = None) -> None:
    """Invalidate the Simple-mode directory-signature reconciliation cache."""
    with _SIMPLE_RECONCILE_LOCK:
        if server_id is None:
            _SIMPLE_RECONCILE_SIGNATURES.clear()
        else:
            _SIMPLE_RECONCILE_SIGNATURES.pop(server_id, None)


def clear_simple_jar_icon_cache() -> None:
    """Clear Simple-mode in-memory JAR icon and reconcile-signature caches (primarily for tests)."""
    with _SIMPLE_JAR_ICON_CACHE_LOCK:
        _SIMPLE_JAR_ICON_CACHE.clear()
    invalidate_simple_reconcile_cache()


def _compute_simple_addon_dir_signature(server: Any) -> tuple[Any, ...] | None:
    if server is None or server.deployment is None or not server.deployment.root_path:
        return None
    server_dir = Path(server.deployment.server_directory())
    server_type_str = (
        server.server_type.value
        if hasattr(server.server_type, "value")
        else str(getattr(server, "server_type", "") or "")
    )
    primary_dir = get_addon_dir_name(server_type_str)
    scan_dirs = tuple(dict.fromkeys([primary_dir, "plugins", "mods"]))
    dir_sigs: list[tuple[str, int, tuple[tuple[str, int, int], ...]]] = []
    for dir_name in scan_dirs:
        addon_dir = server_dir / dir_name
        try:
            dir_st = addon_dir.stat()
        except OSError:
            dir_sigs.append((dir_name, -1, ()))
            continue
        entries: list[tuple[str, int, int]] = []
        try:
            with os.scandir(addon_dir) as it:
                for entry in it:
                    low = entry.name.lower()
                    if not (low.endswith(".jar") or low.endswith(".jar.disabled")):
                        continue
                    try:
                        st = entry.stat()
                        entries.append((entry.name, st.st_mtime_ns, st.st_size))
                    except OSError:
                        continue
        except OSError:
            return None
        entries.sort()
        dir_sigs.append((dir_name, dir_st.st_mtime_ns, tuple(entries)))
    return (str(server_dir), server_type_str, tuple(dir_sigs))


def _strip_internal_plugin_fields(item: dict[str, Any]) -> dict[str, Any]:
    for key in _INTERNAL_PLUGIN_KEYS:
        item.pop(key, None)
    return item


def _resolve_simple_jar_icon_data_url(
    server: Any,
    filename: str | None,
    *,
    is_disabled_on_disk: bool = False,
) -> str | None:
    if (
        server is None
        or server.deployment is None
        or not server.deployment.root_path
        or not filename
    ):
        return None
    if "/" in filename or "\\" in filename or ".." in filename or "\x00" in filename:
        return None

    server_dir = Path(server.deployment.server_directory())
    server_type_str = (
        server.server_type.value
        if hasattr(server.server_type, "value")
        else str(getattr(server, "server_type", "") or "")
    )
    primary_dir = get_addon_dir_name(server_type_str)
    scan_dirs = list(dict.fromkeys([primary_dir, "mods", "plugins"]))

    if filename.lower().endswith(".jar.disabled"):
        name_candidates = [filename, filename[:-9]]
    elif is_disabled_on_disk:
        name_candidates = [f"{filename}.disabled", filename]
    else:
        name_candidates = [filename, f"{filename}.disabled"]

    jar_path: Path | None = None
    for dir_name in scan_dirs:
        addon_dir = server_dir / dir_name
        if not addon_dir.is_dir() or addon_dir.is_symlink():
            continue
        for cand_name in name_candidates:
            candidate = addon_dir / cand_name
            if candidate.is_file() and not candidate.is_symlink():
                jar_path = candidate
                break
        if jar_path is not None:
            break

    if jar_path is None:
        return None

    try:
        st = jar_path.stat()
    except OSError:
        return None

    cache_key = (str(jar_path), st.st_mtime_ns, st.st_size, server_type_str)
    with _SIMPLE_JAR_ICON_CACHE_LOCK:
        if cache_key in _SIMPLE_JAR_ICON_CACHE:
            _SIMPLE_JAR_ICON_CACHE.move_to_end(cache_key)
            return _SIMPLE_JAR_ICON_CACHE[cache_key]

    icon_data_url: str | None = None
    with contextlib.suppress(Exception):
        meta = parse_jar_metadata(
            jar_path,
            preferred_server_type=server_type_str,
            include_java_version=False,
        )
        icon_data_url = meta.icon_data_url

    with _SIMPLE_JAR_ICON_CACHE_LOCK:
        _SIMPLE_JAR_ICON_CACHE[cache_key] = icon_data_url
        _SIMPLE_JAR_ICON_CACHE.move_to_end(cache_key)
        while len(_SIMPLE_JAR_ICON_CACHE) > _SIMPLE_JAR_ICON_CACHE_MAX:
            _SIMPLE_JAR_ICON_CACHE.popitem(last=False)
    return icon_data_url


def _apply_cached_branch_icons(items: list[dict[str, Any]]) -> None:
    for item in items:
        if not item.get("icon_url") and item.get("_sha256"):
            item["icon_url"] = get_cached_icon_data_url(f"jar:{item['_sha256']}")


def _apply_enriched_metadata_to_items(
    items: list[dict[str, Any]],
    enriched: dict[str, Any],
    cached_icons: dict[str, str],
) -> list[tuple[str, list[str]]]:
    pending_remote_icons: list[tuple[str, list[str]]] = []
    for item in items:
        meta_info = enriched.get(item["plugin_id"])
        if meta_info is not None:
            if not item.get("description") and meta_info.description:
                item["description"] = meta_info.description
            if not item.get("icon_url") and meta_info.icon_url:
                remote_url = meta_info.icon_url
                if remote_url in cached_icons:
                    item["icon_url"] = cached_icons[remote_url]
                else:
                    local_icon = get_cached_icon_data_url(f"url:{remote_url}")
                    if local_icon:
                        item["icon_url"] = local_icon
                    else:
                        item["icon_url"] = remote_url
                        if not is_icon_negatively_cached(f"url:{remote_url}"):
                            cache_keys = [f"url:{remote_url}"]
                            if item.get("_sha256"):
                                cache_keys.append(f"jar:{item['_sha256']}")
                            pending_remote_icons.append((remote_url, cache_keys))
        else:
            cur_icon = item.get("icon_url")
            if isinstance(cur_icon, str) and cur_icon in cached_icons:
                item["icon_url"] = cached_icons[cur_icon]
    return pending_remote_icons


async def _run_branch_enrichment_bg(
    uncached_inputs: list[AddonEnrichmentInput],
    sha256_by_key: dict[str, str],
    initial_remote_icons: list[tuple[str, list[str]]],
) -> tuple[dict[str, Any], dict[str, str]]:
    enriched: dict[str, Any] = {}
    remote_icon_items = list(initial_remote_icons)
    if uncached_inputs:
        with contextlib.suppress(Exception):
            enriched = await batch_enrich_modrinth_metadata(uncached_inputs)
            for key, meta_info in enriched.items():
                icon_url = getattr(meta_info, "icon_url", None)
                if not icon_url or is_icon_negatively_cached(f"url:{icon_url}"):
                    continue
                cache_keys = [f"url:{icon_url}"]
                sha256 = sha256_by_key.get(key)
                if sha256:
                    cache_keys.append(f"jar:{sha256}")
                remote_icon_items.append((icon_url, cache_keys))

    cached_icons: dict[str, str] = {}
    if remote_icon_items:
        with contextlib.suppress(Exception):
            cached_icons = await cache_remote_icons_bounded(remote_icon_items)
    return enriched, cached_icons


async def _enrich_branch_plugin_items(
    items: list[dict[str, Any]],
    *,
    server_id: str = "",
    branch_name: str = "main",
) -> tuple[list[dict[str, Any]], bool]:
    # Step B (Instant, Offline Disk/Memory Cache): check jar:<sha256> off the event loop
    await asyncio.to_thread(_apply_cached_branch_icons, items)

    # Step C (Instant local enrichment cache hits; remote fetches run in single-flight bg task)
    enrich_inputs = [
        AddonEnrichmentInput(
            key=item["plugin_id"],
            project_id=item.get("external_project_id"),
            sha512=item.get("_sha512"),
            sha1=item.get("_sha1"),
        )
        for item in items
        if (not item.get("icon_url") or not item.get("description"))
        and (item.get("external_project_id") or item.get("_sha512") or item.get("_sha1"))
    ]
    cached_hits, uncached_inputs = (
        lookup_cached_modrinth_metadata(enrich_inputs) if enrich_inputs else ({}, [])
    )
    pending_remote_icons = (
        _apply_enriched_metadata_to_items(items, cached_hits, {}) if cached_hits else []
    )

    enrichment_pending = False
    if uncached_inputs or pending_remote_icons:
        flight_key = (server_id, branch_name) if server_id else None
        existing_task = (
            _BRANCH_ENRICHMENT_TASKS.get(flight_key) if flight_key is not None else None
        )
        if existing_task is not None and not existing_task.done():
            enrichment_pending = True
        else:
            sha256_by_key = {
                item["plugin_id"]: str(item["_sha256"])
                for item in items
                if item.get("_sha256")
            }
            task = asyncio.create_task(
                _run_branch_enrichment_bg(
                    uncached_inputs,
                    sha256_by_key,
                    pending_remote_icons,
                )
            )
            if flight_key is not None:
                _BRANCH_ENRICHMENT_TASKS[flight_key] = task

                def _cleanup(
                    done_task: asyncio.Task[tuple[dict[str, Any], dict[str, str]]],
                    k: tuple[str, str] = flight_key,
                ) -> None:
                    if _BRANCH_ENRICHMENT_TASKS.get(k) is done_task:
                        _BRANCH_ENRICHMENT_TASKS.pop(k, None)

                task.add_done_callback(_cleanup)

            try:
                bg_enriched, bg_icons = await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=_INLINE_ENRICHMENT_BUDGET_SECONDS,
                )
                _apply_enriched_metadata_to_items(items, bg_enriched, bg_icons)
            except TimeoutError:
                enrichment_pending = True

    for item in items:
        _strip_internal_plugin_fields(item)
    return items, enrichment_pending


def _simple_plugin_payloads(
    server: Any, plugins: Sequence[Any],
) -> tuple[list[dict[str, Any]], list[tuple[str, list[str]]]]:
    payloads: list[dict[str, Any]] = []
    remote_icon_items: list[tuple[str, list[str]]] = []

    for p in plugins:
        data = dict(p.__dict__)
        icon_url = data.get("icon_url")
        if isinstance(icon_url, str) and icon_url.startswith("https://"):
            cached = get_cached_icon_data_url(f"url:{icon_url}")
            if cached:
                data["icon_url"] = cached
            elif not is_icon_negatively_cached(f"url:{icon_url}"):
                remote_icon_items.append((icon_url, [f"url:{icon_url}"]))
        elif not icon_url:
            extracted = _resolve_simple_jar_icon_data_url(
                server,
                data.get("filename"),
                is_disabled_on_disk=bool(data.get("is_disabled_on_disk")),
            )
            if extracted:
                data["icon_url"] = extracted
        payloads.append(data)
    return payloads, remote_icon_items


async def _to_simple_plugin_responses(
    server: Any,
    plugins: Sequence[Any],
    *,
    server_id: str = "",
) -> tuple[list[PluginResponse], bool]:
    payloads, remote_icon_items = await asyncio.to_thread(_simple_plugin_payloads, server, plugins)
    enrichment_pending = False
    if remote_icon_items:
        flight_key = server_id or None
        existing = _SIMPLE_ICON_TASKS.get(flight_key) if flight_key is not None else None
        if existing is not None and not existing.done():
            enrichment_pending = True
        else:
            task = asyncio.create_task(cache_remote_icons_bounded(remote_icon_items))
            if flight_key is not None:
                _SIMPLE_ICON_TASKS[flight_key] = task

                def _cleanup_icon(
                    done_task: asyncio.Task[dict[str, str]],
                    k: str = flight_key,
                ) -> None:
                    if _SIMPLE_ICON_TASKS.get(k) is done_task:
                        _SIMPLE_ICON_TASKS.pop(k, None)

                task.add_done_callback(_cleanup_icon)
            try:
                cached_icons = await asyncio.wait_for(
                    asyncio.shield(task),
                    timeout=_INLINE_ENRICHMENT_BUDGET_SECONDS,
                )
                for data in payloads:
                    cur_icon = data.get("icon_url")
                    if isinstance(cur_icon, str) and cur_icon in cached_icons:
                        data["icon_url"] = cached_icons[cur_icon]
            except TimeoutError:
                enrichment_pending = True

    return [PluginResponse(**data) for data in payloads], enrichment_pending


def _schedule_simple_background_reconcile(
    server_id: str,
    command_bus: CommandBus,
) -> None:
    existing = _SIMPLE_ENRICHMENT_TASKS.get(server_id)
    if existing is not None and not existing.done():
        return

    async def _bg() -> None:
        with contextlib.suppress(Exception):
            await command_bus.send(
                ReconcilePluginsCommand(server_id=server_id, defer_remote_enrichment=False)
            )

    task = asyncio.create_task(_bg())
    _SIMPLE_ENRICHMENT_TASKS[server_id] = task

    def _cleanup(done_task: asyncio.Task[Any], sid: str = server_id) -> None:
        if _SIMPLE_ENRICHMENT_TASKS.get(sid) is done_task:
            _SIMPLE_ENRICHMENT_TASKS.pop(sid, None)

    task.add_done_callback(_cleanup)


@router.get(
    "",
    response_model=list[PluginResponse],
    dependencies=[Depends(require_server_permission("server.{id}.plugins.view"))],
)
async def list_plugins(
    server_id: str,
    response: Response,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    branch: str | None = Query(default=None),
) -> list[PluginResponse]:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        items, has_uncommitted = await asyncio.to_thread(
            list_branch_plugins, server, effective_branch
        )
        items, enrichment_pending = await _enrich_branch_plugin_items(
            items, server_id=server_id, branch_name=effective_branch
        )
        if has_uncommitted:
            response.headers["X-ONX-Has-Uncommitted"] = "true"
        if enrichment_pending:
            response.headers["X-ONX-Enrichment-Pending"] = "true"
        return [PluginResponse(**item) for item in items]

    dir_sig = await asyncio.to_thread(_compute_simple_addon_dir_signature, server)
    with _SIMPLE_RECONCILE_LOCK:
        cached_sig = _SIMPLE_RECONCILE_SIGNATURES.get(server_id)

    enrichment_pending = False
    if dir_sig is None or dir_sig != cached_sig:
        reconcile_res = await command_bus.send(
            ReconcilePluginsCommand(server_id=server_id, defer_remote_enrichment=True)
        )
        if dir_sig is not None and getattr(reconcile_res, "success", False):
            with _SIMPLE_RECONCILE_LOCK:
                _SIMPLE_RECONCILE_SIGNATURES[server_id] = dir_sig
        reconcile_data = getattr(reconcile_res, "data", None)
        if isinstance(reconcile_data, dict) and reconcile_data.get("enrichment_pending"):
            enrichment_pending = True
            _schedule_simple_background_reconcile(server_id, command_bus)

    q = ListPluginsQuery(server_id=server_id)
    plugins = await query_bus.ask(q)
    responses, icons_pending = await _to_simple_plugin_responses(
        server, plugins, server_id=server_id
    )
    if enrichment_pending or icons_pending:
        response.headers["X-ONX-Enrichment-Pending"] = "true"
    return responses


@router.post(
    "/reconcile",
    response_model=dict,
    dependencies=[Depends(require_server_permission("server.{id}.plugins"))],
)
async def reconcile_plugins(
    server_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
) -> dict:
    server = await _load_server_aggregate(server_id)
    if server is None:
        raise NotFoundError(f"Server '{server_id}' not found")
    if server.mode == ServerMode.ADVANCED:
        raise ValidationError("Advanced add-on inventory is read from the selected branch.")
    invalidate_simple_reconcile_cache(server_id)
    result = await command_bus.send(ReconcilePluginsCommand(server_id=server_id))
    return check_command_result(result)


_MOD_FAMILY_LOADERS = frozenset({"fabric", "forge", "neoforge", "quilt"})
_PLUGIN_FAMILY_LOADERS = frozenset(
    {
        "paper",
        "purpur",
        "spigot",
        "bukkit",
        "folia",
        "velocity",
        "bungeecord",
        "waterfall",
        "minestom",
    }
)


@router.get(
    "/marketplace/search",
    response_model=PluginSearchResultsResponse,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def search_marketplace(
    server_id: str,
    query: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    project_type: str | None = Query(default=None),
    loader: str = Query(default="", max_length=50),
    sort: Literal["relevance", "downloads", "follows", "newest", "updated"] = Query(
        default="relevance"
    ),
    game_version: str | None = Query(default=None, max_length=32),
    category: str | None = Query(default=None, pattern="^[a-z0-9-]{1,50}$"),
    server_side: Literal["required", "optional"] | None = None,
    compatible_only: bool = Query(default=False),
    branch: str | None = Query(default=None, max_length=128),
) -> PluginSearchResultsResponse:
    provider = build_plugin_catalog_provider()
    effective_project_type = (
        project_type.strip().lower() if project_type and project_type.strip() else None
    )
    effective_loader = loader.strip() or None
    effective_game_version = (
        game_version.strip() if game_version and game_version.strip() else None
    )

    if compatible_only:
        server = await _load_server_aggregate(server_id)
        if server is not None:
            st = (
                server.server_type.value.lower()
                if hasattr(server.server_type, "value")
                else str(getattr(server, "server_type", "") or "").lower()
            )
            mc_ver = str(server.minecraft_version) if server.minecraft_version else None
            clean_branch = (branch or "").strip()
            if clean_branch:
                with contextlib.suppress(Exception):
                    from app.modules.plugin.application.branch_plugins import (
                        resolve_branch_lockfile,
                    )

                    branch_lf = resolve_branch_lockfile(
                        server_id,
                        server.deployment.server_dir,
                        clean_branch,
                    )
                    if branch_lf is not None:
                        if branch_lf.loader and branch_lf.loader.id:
                            st = str(branch_lf.loader.id).strip().lower()
                        if branch_lf.mc:
                            mc_ver = str(branch_lf.mc)
            server_family = "mod" if st in _MOD_FAMILY_LOADERS else "plugin"
            if effective_project_type != "modpack":
                effective_project_type = server_family
            if effective_loader is None and st in (_MOD_FAMILY_LOADERS | _PLUGIN_FAMILY_LOADERS):
                effective_loader = st
            if effective_game_version is None and mc_ver:
                effective_game_version = mc_ver

    try:
        page = await provider.search(
            query,
            limit=limit,
            offset=offset,
            project_type=effective_project_type or "plugin",
            loader=effective_loader,
            sort=sort,
            game_version=effective_game_version,
            category=category,
            server_side=server_side,
        )
    except DownloadError as e:
        _translate_provider_download_error(e, not_found_msg="Marketplace search failed")
    return PluginSearchResultsResponse(
        items=[PluginSearchResultResponse(**r.__dict__) for r in page.items],
        total_hits=page.total_hits,
        offset=offset,
        limit=limit,
    )


@router.get(
    "/marketplace/projects/{project_id}/versions",
    response_model=PluginVersionsResponse,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def get_project_versions(
    server_id: str,
    project_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    branch: str | None = Query(default=None, max_length=128),
) -> PluginVersionsResponse:
    server = await query_bus.ask(GetServerQuery(server_id=server_id))
    provider = build_plugin_catalog_provider()
    try:
        page = await provider.get_project_versions(project_id)
    except DownloadError as e:
        _translate_provider_download_error(
            e, not_found_msg=f"Marketplace project '{project_id}' not found"
        )
    versions = page.items

    selected = None
    notice = ""
    notice_kind = ""
    ordered_versions = versions
    if server is not None:
        eff_server_type = server.server_type
        eff_mc_version = server.minecraft_version
        clean_branch = (branch or "").strip()
        if clean_branch:
            with contextlib.suppress(Exception):
                from app.modules.plugin.application.branch_plugins import (
                    resolve_branch_lockfile,
                )

                srv_agg = await _load_server_aggregate(server_id)
                srv_dir = srv_agg.deployment.server_dir if srv_agg is not None else None
                if srv_dir:
                    branch_lf = resolve_branch_lockfile(server_id, srv_dir, clean_branch)
                    if branch_lf is not None:
                        if branch_lf.loader and branch_lf.loader.id:
                            eff_server_type = str(branch_lf.loader.id).strip().lower()
                        if branch_lf.mc:
                            eff_mc_version = str(branch_lf.mc)
        selection = select_best_version(
            server_type=eff_server_type,
            minecraft_version=eff_mc_version,
            versions=versions,
        )
        if selection.selected is not None:
            selected = _to_version_response(selection.selected)
        if selection.available:
            ordered_versions = list(selection.available)
        notice = selection.notice
        notice_kind = selection.notice_kind

    versions_response = [_to_version_response(v) for v in ordered_versions]

    return PluginVersionsResponse(
        project_id=project_id,
        versions=versions_response[offset : offset + limit],
        selected=selected,
        notice=notice,
        notice_kind=notice_kind,
        total=page.total,
    )


@router.post(
    "/marketplace/install",
    response_model=InstallModrinthPluginResponse,
    status_code=201,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def install_from_marketplace(
    server_id: str,
    body: InstallModrinthPluginRequest,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> InstallModrinthPluginResponse:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or body.branch or "main").strip() or "main"
        data = await install_branch_modrinth_plugin(
            server=server,
            branch_name=effective_branch,
            project_id=body.project_id,
            version_id=body.version_id,
            minecraft_version=body.minecraft_version,
            event_bus=event_bus,
        )
        return InstallModrinthPluginResponse(**data)

    cmd = InstallModrinthPluginCommand(
        server_id=server_id,
        project_id=body.project_id,
        version_id=body.version_id,
        minecraft_version=body.minecraft_version,
    )
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    data = check_command_result(result)
    return InstallModrinthPluginResponse(**data)


@router.get(
    "/{plugin_id}",
    response_model=PluginResponse,
    dependencies=[Depends(require_server_permission("server.{id}.plugins.view"))],
)
async def get_plugin(
    server_id: str,
    plugin_id: str,
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    branch: str | None = Query(default=None),
) -> PluginResponse:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        items, _ = await asyncio.to_thread(list_branch_plugins, server, effective_branch)
        for item in items:
            if item["plugin_id"] == plugin_id:
                await _enrich_branch_plugin_items(
                    [item], server_id=server_id, branch_name=effective_branch
                )
                return PluginResponse(**item)
        raise HTTPException(status_code=404, detail="Plugin not found on this branch")

    result = await query_bus.ask(GetPluginQuery(plugin_id=plugin_id))
    if result.server_id != server_id:
        raise HTTPException(status_code=404, detail="Plugin not found on this server")
    enriched, _ = await _to_simple_plugin_responses(server, [result], server_id=server_id)
    return enriched[0]


@router.delete(
    "/{plugin_id}",
    status_code=204,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def uninstall_plugin(
    server_id: str,
    plugin_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> None:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        await remove_branch_plugin(
            server=server,
            branch_name=effective_branch,
            plugin_identifier=plugin_id,
            event_bus=event_bus,
        )
        return

    plugin = await query_bus.ask(GetPluginQuery(plugin_id=plugin_id))
    if plugin.server_id != server_id:
        raise HTTPException(status_code=404, detail="Plugin not found on this server")
    cmd = UninstallPluginCommand(plugin_id=plugin_id)
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    check_command_result(result)


@router.post(
    "/{plugin_id}/enable",
    response_model=dict,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def enable_plugin(
    server_id: str,
    plugin_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> dict:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        return await toggle_branch_plugin(
            server=server,
            branch_name=effective_branch,
            plugin_identifier=plugin_id,
            enabled=True,
            event_bus=event_bus,
        )

    plugin = await query_bus.ask(GetPluginQuery(plugin_id=plugin_id))
    if plugin.server_id != server_id:
        raise HTTPException(status_code=404, detail="Plugin not found on this server")
    cmd = EnablePluginCommand(plugin_id=plugin_id)
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    return check_command_result(result)


@router.post(
    "/{plugin_id}/disable",
    response_model=dict,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def disable_plugin(
    server_id: str,
    plugin_id: str,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    query_bus: Annotated[QueryBus, Depends(get_query_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> dict:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        return await toggle_branch_plugin(
            server=server,
            branch_name=effective_branch,
            plugin_identifier=plugin_id,
            enabled=False,
            event_bus=event_bus,
        )

    plugin = await query_bus.ask(GetPluginQuery(plugin_id=plugin_id))
    if plugin.server_id != server_id:
        raise HTTPException(status_code=404, detail="Plugin not found on this server")
    cmd = DisablePluginCommand(plugin_id=plugin_id)
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    return check_command_result(result)


@router.post(
    "/upload",
    response_model=dict,
    status_code=201,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def upload_mod(
    server_id: str,
    file: UploadFile,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> dict:
    max_mb = AppSettings().files_max_upload_size_mb
    max_bytes = max_mb * 1024 * 1024 if max_mb > 0 else 0
    chunk_size = 64 * 1024
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = await file.read(chunk_size)
        if not chunk:
            break
        total_bytes += len(chunk)
        if max_bytes > 0 and total_bytes > max_bytes:
            raise MCSError(
                message=f"Uploaded plugin exceeds maximum allowed size of {max_mb} MB",
                code="FILE_TOO_LARGE",
                http_status=413,
            )
        chunks.append(chunk)
    content = b"".join(chunks)

    filename = file.filename or "addon.jar"
    server = await _load_server_aggregate(server_id)
    if server is None:
        raise NotFoundError(f"Server '{server_id}' not found")
    if server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        return await upload_branch_addon(
            server=server,
            branch_name=effective_branch,
            filename=filename,
            file_content=content,
            event_bus=event_bus,
        )

    cmd = UploadModCommand(
        server_id=server_id,
        filename=filename,
        file_content=content,
    )
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    return check_command_result(result)


@router.post(
    "/toggle",
    response_model=dict,
    dependencies=[
        Depends(require_server_permission("server.{id}.plugins")),
    ],
)
async def toggle_mod(
    server_id: str,
    body: ToggleModStateRequest,
    command_bus: Annotated[CommandBus, Depends(get_command_bus)],
    event_bus: Annotated[EventBus, Depends(get_event_bus)],
    branch: str | None = Query(default=None),
) -> dict:
    server = await _load_server_aggregate(server_id)
    if server is not None and server.mode == ServerMode.ADVANCED:
        effective_branch = (branch or "main").strip() or "main"
        ident = body.plugin_id or body.mod_id or ""
        return await toggle_branch_plugin(
            server=server,
            branch_name=effective_branch,
            plugin_identifier=ident,
            enabled=body.enabled,
            event_bus=event_bus,
        )

    cmd = ToggleModStateCommand(
        server_id=server_id,
        mod_id=body.mod_id,
        plugin_id=body.plugin_id,
        enabled=body.enabled,
    )
    result = await command_bus.send(cmd)
    invalidate_simple_reconcile_cache(server_id)
    return check_command_result(result)

