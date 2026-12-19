"""Consolidated tests for modpack parsing, LEC, NBT/SLP health gate, upgrade matrix, and API."""

from __future__ import annotations

import asyncio
import dataclasses
import gzip
import hashlib
import io
import json
import os
import socket
import stat
import struct
import subprocess
import time
import uuid
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.api.v1.routers import modpacks_upgrades as router
from app.api.v1.routers.modpacks_upgrades import _merge_modpack_server_properties, install_modpack
from app.api.v1.schemas.modpacks_upgrades import (
    LecPrewarmRequest,
    ModpackInstallRequest,
    PlanUpgradeRequest,
)
from app.api.v1.schemas.operation import OperationDetailResponse, OperationStepResponse
from app.core.allowlist import SymlinkEscapeError
from app.core.config import AppSettings
from app.core.event_bus import DomainEvent, EventBus, EventHandler
from app.core.exceptions import (
    CaseCollisionError,
    ConflictError,
    CorruptedDownloadError,
    CurseForgeApiKeyMissingError,
    DownloadError,
    HostileExecutableError,
    InsufficientStorageError,
    LecMissingError,
    ManualDownloadRequiredError,
    MasterKekVersionMismatchError,
    MergeConflictError,
    ModpackFormatError,
    NotFoundError,
    OversizedGitTrackedFileError,
    SecurityPermissionError,
    UnsupportedForgeVersionError,
    UpgradeBlockerError,
    ValidationError,
    VersionNotFoundError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.backup.domain.aggregate import VerifiedBackupReceipt
from app.modules.backup.infrastructure.models import BackupJobModel
from app.modules.operations.application.services.executor import OperationRecoveryReconciler
from app.modules.operations.application.services.operation_service import (
    get_operation_service,
    reset_operation_service,
)
from app.modules.operations.domain.aggregate import Operation
from app.modules.operations.domain.enums import OperationStatus, StepStatus
from app.modules.operations.domain.events import OperationStepEvent
from app.modules.operations.infrastructure.models import OperationModel, OperationStepModel
from app.modules.plugin.application.commands import reconcile_plugins
from app.modules.plugin.application.services.version_selector import select_best_version
from app.modules.plugin.infrastructure.models import PluginModel
from app.modules.plugin.infrastructure.providers.base import (
    PluginFile,
    PluginVersionInfo,
    PluginVersionsPage,
)
from app.modules.plugin.infrastructure.providers.modrinth import (
    ModrinthDependency,
    ModrinthProjectMeta,
    ModrinthVersionRecord,
)
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.services.import_service import cleanup_old_staging_directories
from app.modules.server.application.services.jar_service import (
    SERVER_TYPES_REQUIRING_MANUAL_INSTALL,
    SOFTWARE_METADATA,
    PaperBuildResolution,
    _resolve_quilt_url,
    clear_metadata_cache,
    fetch_forge_versions,
    fetch_quilt_versions,
    resolve_paper_build,
    resolve_quilt_loader_version,
    validate_forge_supported_version,
)
from app.modules.server.domain.value_objects import ServerType
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.docker import resolve_docker_image
from app.modules.server.infrastructure.signal_detection import (
    matches_boot_done_regex,
    poll_boot_signals,
    strip_ansi_codes,
)
from app.modules.storage.base import StorageResult
from app.modules.storage.encryption import BackupEncryption
from app.modules.storage.local import LocalStorage
from app.modules.versioning.application.loader_ref import derive_loader_ref_from_parts
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.modpack_lockfile_builder import (
    advance_base_overrides_per_file,
    build_lockfile_from_install_plan,
    store_base_overrides_in_cas,
)
from app.modules.versioning.application.modpack_upgrade_service import (
    ModpackUpgradeService,
    SQLServerUpgradeRepository,
    _normalize_target_lec_key,
)
from app.modules.versioning.application.refresh_orchestrator import (
    RETENTION_UNTIL_CONFIRM,
    RETENTION_UNTIL_HEALTH_GATE,
    HealthGateResult,
    LiveRefreshRequest,
    LiveRefreshService,
    RefreshOrchestrator,
    Tier1BackupServiceAdapter,
)
from app.modules.versioning.application.refresh_recovery import RefreshStartupReconciler
from app.modules.versioning.application.repo_lease import RepoLeaseManager
from app.modules.versioning.application.upgrade_health_gate import (
    CHECK_LOCAL_SLP,
    CHECK_NETWORK_REACHABILITY,
    CHECK_RCON_FLUSH,
    CHECK_STARTUP_LOG,
    CHECK_WORLD_NBT,
    STEP_1_STDOUT_DONE,
    STEP_2_TCP_RCON_FLUSH,
    STEP_3_NBT_DATA_VERSION,
    STEP_4_DIMENSION_SMOKE,
    UpgradeHealthGateEvaluator,
    check_dimension_smoke_paths,
    validate_health_gate_timeout,
)
from app.modules.versioning.application.upgrade_merge import (
    assert_tree_ready_for_upgrade_export,
    merge_upgrade_configs,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LecRef,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.domain.port_sets import HostPortSet
from app.modules.versioning.domain.runtime_liveness import RuntimeLiveness, RuntimeState
from app.modules.versioning.infrastructure import (
    curseforge_adapter,
    download_allowlist,
    lec_builder,
    modpack_parser,
    transfer_telemetry,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchStartRequest,
    BranchStartResult,
)
from app.modules.versioning.infrastructure.btrfs_zfs_driver import BtrfsZfsSnapshotDriver
from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
from app.modules.versioning.infrastructure.clean_export import (
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.curseforge_adapter import (
    download_curseforge_plan_files,
    parse_curseforge_zip,
    resolve_manual_download_upload,
)
from app.modules.versioning.infrastructure.download_allowlist import VerifiedDownloadResult
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.java_floor import (
    map_java_major_to_temurin_tag,
    resolve_java_floor_from_mc_version,
    resolve_java_major,
    temurin_docker_image_for_java_major,
)
from app.modules.versioning.infrastructure.lec_builder import (
    QUILT_DEFAULT_MAIN_CLASS,
    VANILLA_MANIFEST_URL,
    LecBuilder,
    LecBuildResult,
)
from app.modules.versioning.infrastructure.lec_store import (
    ALLOWED_LEC_TREES,
    EXPORT_MARKER_NAME,
    FORBIDDEN_LEC_ROOT_FILES,
    LecStore,
)
from app.modules.versioning.infrastructure.mc_slp import (
    SlpProbeResult,
    _encode_varint,
    _pack_packet,
    _read_varint,
    probe_minecraft_slp,
    slp_version_matches_mc,
)
from app.modules.versioning.infrastructure.models import (
    LoaderEnvCacheEntryModel,
    PanelIntegrationSecretModel,
    ServerBranchModel,
    ServerDataTemplateModel,
    ServerUpgradeModel,
)
from app.modules.versioning.infrastructure.modpack_parser import (
    DISCARDED_ROOT_FILES,
    FORBIDDEN_PREFIXES,
    InstallPlan,
    InstallPlanFile,
    InstallPlanOverride,
    ManualDownloadBlocker,
    classify_and_validate_target_path,
    extract_overrides_safely,
    parse_mrpack,
    read_zip_member_bounded,
    validate_archive_quarantine,
    validate_forge_mc_version,
)
from app.modules.versioning.infrastructure.nbt_reader import (
    MAX_NBT_UNCOMPRESSED_BYTES,
    TAG_BYTE,
    TAG_BYTE_ARRAY,
    TAG_COMPOUND,
    TAG_DOUBLE,
    TAG_END,
    TAG_FLOAT,
    TAG_INT,
    TAG_INT_ARRAY,
    TAG_LIST,
    TAG_LONG,
    TAG_LONG_ARRAY,
    TAG_SHORT,
    TAG_STRING,
    NbtParseError,
    known_data_version_for_mc,
    parse_nbt_bytes,
    read_level_dat_version,
    verify_level_dat_target,
)
from app.modules.versioning.infrastructure.panel_secret_store import (
    CURSEFORGE_API_KEY_NAME,
    ENCRYPTION_MODE_MASTER_KEK,
    ENCRYPTION_MODE_PANEL_LOCAL,
    decrypt_panel_secret,
    delete_panel_secret,
    encrypt_panel_secret,
    get_panel_secret_status,
    make_api_key_hint,
    resolve_curseforge_api_key,
    set_panel_secret,
)
from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRepository
from app.modules.versioning.infrastructure.upgrade_matrix import (
    CompatibilityMatrix,
    MatrixEntry,
    MatrixStatus,
    build_compatibility_matrix,
)
from tests.helpers import (
    build_test_app,
    make_jar_bytes,
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_membership,
    seed_server,
    seed_system_state,
    seed_user,
)

# ---------------------------------------------------------------------------
# Shared constants, markers & lightweight builders / fakes
# ---------------------------------------------------------------------------

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason="CAS / LEC / staging swap requires a POSIX host; Windows is Simple-only",
)

MODRINTH_CDN = "https://cdn.modrinth.com/data/abc/versions/1/file.jar"
CF_CDN = "https://edge.forgecdn.net/files/1/2/file.jar"
SIMPLE_SERVER_ID = "srv-p55-simple"
ADV_SERVER_ID = "srv-p55-adv"
CF_SECRET_KEY = "cf-super-secret-api-key-9876"


def _install_public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(host: object, port: object = 443, *args: object, **_kwargs: object):
        _ = host, args
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", int(port or 443)))]  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _hashes(payload: bytes) -> tuple[str, str, str]:
    return (
        hashlib.sha256(payload).hexdigest(),
        hashlib.sha512(payload).hexdigest(),
        hashlib.sha1(payload).hexdigest(),
    )


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha512(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


def _write_file(path: Path, content: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)


def _make_settings(tmp_path: Path, **kwargs: Any) -> AppSettings:
    values: dict[str, Any] = {
        "host_state_dir": str(tmp_path / "host-state"),
        "servers_data_dir": str(tmp_path / "servers"),
    }
    values.update(kwargs)
    return AppSettings(**values)


def _make_layout(tmp_path: Path) -> tuple[AppSettings, HostStateLayout]:
    settings = _make_settings(tmp_path)
    return settings, ensure_host_state_layout(settings)


def _write_zip(path: Path, entries: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            # Preserve raw names on Windows so zipfile does not normalize backslashes
            info = zipfile.ZipInfo(name)
            info.filename = name
            info.compress_type = zf.compression
            zf.writestr(info, data)
    return path


def _mrpack_entry(path: str, data: bytes) -> dict[str, Any]:
    return {
        "path": path,
        "hashes": {"sha1": _sha1(data), "sha512": _sha512(data)},
        "fileSize": len(data),
        "downloads": [MODRINTH_CDN],
    }


def _mrpack_index(
    *,
    files: list[dict[str, Any]] | None = None,
    dependencies: dict[str, str] | None = None,
    format_version: int = 1,
    game: str = "minecraft",
    name: str = "Test Pack",
) -> dict[str, Any]:
    return {
        "formatVersion": format_version,
        "game": game,
        "versionId": "1.0.0",
        "name": name,
        "files": files or [],
        "dependencies": dependencies
        if dependencies is not None
        else {"minecraft": "1.20.1", "fabric-loader": "0.15.11"},
    }


def _write_mrpack(
    path: Path, index: dict[str, Any], overrides: dict[str, bytes] | None = None
) -> Path:
    entries = {"modrinth.index.json": json.dumps(index).encode("utf-8")}
    entries.update(overrides or {})
    return _write_zip(path, entries)


def _make_mrpack_bytes(
    *,
    mc_version: str = "1.20.4",
    loader_key: str = "fabric-loader",
    loader_version: str = "0.16.0",
    files: list[dict[str, Any]] | None = None,
    overrides: dict[str, bytes] | None = None,
    client_overrides: dict[str, bytes] | None = None,
    name: str = "Test Modpack",
) -> bytes:
    buf = io.BytesIO()
    index = {
        "formatVersion": 1,
        "game": "minecraft",
        "versionId": "1.0.0",
        "name": name,
        "dependencies": {
            "minecraft": mc_version,
            loader_key: loader_version,
        },
        "files": files or [],
    }
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("modrinth.index.json", json.dumps(index))
        for rel, content in (overrides or {}).items():
            zf.writestr(f"overrides/{rel}", content)
        for rel, content in (client_overrides or {}).items():
            zf.writestr(f"client-overrides/{rel}", content)
    return buf.getvalue()


def _cf_manifest(
    *,
    mc: str = "1.20.1",
    loaders: tuple[str, ...] = ("forge-47.2.0",),
    files: tuple[tuple[int, int, bool], ...] = ((10, 100, True),),
    name: str = "CF Pack",
) -> dict[str, Any]:
    return {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": name,
        "version": "1.0",
        "minecraft": {
            "version": mc,
            "modLoaders": [
                {"id": loader, "primary": index == 0} for index, loader in enumerate(loaders)
            ],
        },
        "files": [
            {"projectID": project_id, "fileID": file_id, "required": required}
            for project_id, file_id, required in files
        ],
        "overrides": "overrides",
    }


def _cf_meta(
    file_id: int,
    name: str,
    data: bytes,
    *,
    download_url: str | None = CF_CDN,
) -> dict[str, Any]:
    return {
        "id": file_id,
        "modId": 500,
        "fileName": name,
        "fileLength": len(data),
        "hashes": [{"value": _sha1(data), "algo": 1}],
        "downloadUrl": download_url,
    }


def _write_cf_zip(
    path: Path, manifest: dict[str, Any], overrides: dict[str, bytes] | None = None
) -> Path:
    entries = {"manifest.json": json.dumps(manifest).encode("utf-8")}
    entries.update(overrides or {})
    return _write_zip(path, entries)


def _make_cf_zip_bytes(
    *,
    mc_version: str = "1.20.4",
    loader_id: str = "fabric-0.16.0",
    files: list[dict[str, Any]] | None = None,
    overrides: dict[str, bytes] | None = None,
    name: str = "CF Test Pack",
) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": name,
        "version": "1.0.0",
        "minecraft": {
            "version": mc_version,
            "modLoaders": [{"id": loader_id, "primary": True}],
        },
        "overrides": "overrides",
        "files": files or [],
    }
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        for rel, content in (overrides or {}).items():
            zf.writestr(f"overrides/{rel}", content)
    return buf.getvalue()


def _nbt_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack(">H", len(raw)) + raw


def _nbt_tag(tag_id: int, name: str, payload: bytes) -> bytes:
    return struct.pack(">B", tag_id) + _nbt_str(name) + payload


def _build_full_level_dat_bytes(
    *,
    data_version: int = 3955,
    version_id: str = "1.21.1",
    version_name: str = "1.21.1",
    level_name: str = "world",
    compress: bool = True,
) -> bytes:
    version_compound = (
        _nbt_tag(TAG_STRING, "Id", _nbt_str(version_id))
        + _nbt_tag(TAG_STRING, "Name", _nbt_str(version_name))
        + _nbt_tag(TAG_BYTE, "Snapshot", struct.pack(">b", 0))
        + struct.pack(">B", TAG_END)
    )
    data_compound = (
        _nbt_tag(TAG_INT, "DataVersion", struct.pack(">i", data_version))
        + _nbt_tag(TAG_STRING, "LevelName", _nbt_str(level_name))
        + _nbt_tag(TAG_COMPOUND, "Version", version_compound)
        + _nbt_tag(TAG_BYTE, "byteVal", struct.pack(">b", -5))
        + _nbt_tag(TAG_SHORT, "shortVal", struct.pack(">h", 1234))
        + _nbt_tag(TAG_LONG, "longVal", struct.pack(">q", 9_999_999_999))
        + _nbt_tag(TAG_FLOAT, "floatVal", struct.pack(">f", 1.5))
        + _nbt_tag(TAG_DOUBLE, "doubleVal", struct.pack(">d", 3.25))
        + _nbt_tag(TAG_BYTE_ARRAY, "bytesVal", struct.pack(">i", 3) + b"\x01\x02\x03")
        + _nbt_tag(
            TAG_LIST,
            "listVal",
            struct.pack(">Bi", TAG_STRING, 2) + _nbt_str("a") + _nbt_str("b"),
        )
        + _nbt_tag(TAG_INT_ARRAY, "intsVal", struct.pack(">i2i", 2, 10, -20))
        + _nbt_tag(TAG_LONG_ARRAY, "longsVal", struct.pack(">i2q", 2, 100, -200))
        + struct.pack(">B", TAG_END)
    )
    root = _nbt_tag(
        TAG_COMPOUND,
        "",
        _nbt_tag(TAG_COMPOUND, "Data", data_compound) + struct.pack(">B", TAG_END),
    )
    return gzip.compress(root) if compress else root


def _write_level_dat(server_root: Path, *, data_version: int, version_name: str) -> Path:
    world_dir = server_root / "world"
    world_dir.mkdir(parents=True, exist_ok=True)
    lvl = world_dir / "level.dat"
    lvl.write_bytes(
        _build_full_level_dat_bytes(
            data_version=data_version,
            version_id=version_name,
            version_name=version_name,
        )
    )
    return lvl


def _ver(
    vid: str,
    pid: str,
    *,
    filename: str = "mod.jar",
    url: str = "https://cdn.modrinth.com/data/x/mod.jar",
    sha512: str = "",
    sha1: str = "",
    environment: str | None = "client_and_server",
    game_versions: tuple[str, ...] = ("1.21.1",),
    loaders: tuple[str, ...] = ("fabric",),
    deps: tuple[ModrinthDependency, ...] = (),
    version_type: str = "release",
) -> ModrinthVersionRecord:
    return ModrinthVersionRecord(
        version_id=vid,
        project_id=pid,
        name=vid,
        version_number="1.0.0",
        version_type=version_type,
        game_versions=game_versions,
        loaders=loaders,
        environment=environment,
        files=(
            PluginFile(
                url=url,
                filename=filename,
                size_bytes=123,
                sha1=sha1 or ("1" * 40),
                sha512=sha512 or ("2" * 128),
                primary=True,
            ),
        ),
        dependencies=deps,
        date_published="2026-01-01T00:00:00Z",
    )


class _FakeModrinth:
    """Strict hash-only fake ModrinthProvider that fails if search() is ever called."""

    def __init__(
        self,
        *,
        version_files: dict[str, ModrinthVersionRecord] | None = None,
        updates: dict[str, ModrinthVersionRecord] | None = None,
        versions_by_id: dict[str, ModrinthVersionRecord] | None = None,
        projects_by_id: dict[str, ModrinthProjectMeta] | None = None,
        project_versions: dict[str, list[ModrinthVersionRecord | PluginVersionInfo]] | None = None,
        client_only: set[str] | None = None,
        matched: dict[str, ModrinthVersionRecord] | None = None,
    ) -> None:
        self.version_files = version_files or {}
        self.updates = updates or {}
        self.versions_by_id = versions_by_id or {}
        self.projects_by_id = projects_by_id or {}
        self.project_versions = project_versions or {}
        self.client_only = client_only or set()
        self.matched = matched or {}
        self.lookup_files_calls: list[list[str]] = []
        self.lookup_updates_calls: list[list[str]] = []
        self.lookup_update_loaders: list[list[str]] = []
        self.get_versions_calls: list[list[str]] = []
        self.classify_calls: list[list[str]] = []

    async def search(self, *args: Any, **kwargs: Any) -> Any:  # pragma: no cover
        del args, kwargs
        raise AssertionError("ModrinthProvider.search() must NEVER be called by upgrade matrix")

    async def lookup_version_files_by_hashes(
        self, hashes: list[str], *, algorithm: str = "sha512"
    ) -> dict[str, ModrinthVersionRecord]:
        assert algorithm == "sha512"
        self.lookup_files_calls.append(list(hashes))
        return {h: self.version_files[h] for h in hashes if h in self.version_files}

    async def lookup_version_updates_by_hashes(
        self,
        hashes: list[str],
        *,
        loaders: list[str] | None = None,
        game_versions: list[str] | None = None,
        algorithm: str = "sha512",
        version_types: tuple[str, ...] = ("release",),
    ) -> dict[str, ModrinthVersionRecord]:
        del game_versions, version_types
        assert algorithm == "sha512"
        self.lookup_updates_calls.append(list(hashes))
        if loaders is not None:
            self.lookup_update_loaders.append(list(loaders))
        return {h: self.updates[h] for h in hashes if h in self.updates}

    async def get_versions_by_ids(
        self, version_ids: list[str]
    ) -> dict[str, ModrinthVersionRecord]:
        self.get_versions_calls.append(list(version_ids))
        return {vid: self.versions_by_id[vid] for vid in version_ids if vid in self.versions_by_id}

    async def get_projects_by_ids(self, project_ids: list[str]) -> dict[str, ModrinthProjectMeta]:
        return {pid: self.projects_by_id[pid] for pid in project_ids if pid in self.projects_by_id}

    async def get_project_versions(
        self, project_id: str, *, limit: int | None = None, offset: int = 0
    ) -> PluginVersionsPage:
        del limit, offset
        items = self.project_versions.get(project_id, [])
        converted = [
            PluginVersionInfo(
                version_id=it.version_id,
                project_id=it.project_id,
                name=it.name,
                version_number=it.version_number,
                game_versions=list(it.game_versions),
                loaders=list(it.loaders),
                files=list(it.files),
                dependencies=[d.project_id for d in it.dependencies if d.project_id],
                date_published=it.date_published,
            )
            if isinstance(it, ModrinthVersionRecord)
            else it
            for it in items
        ]
        for it in items:
            if isinstance(it, ModrinthVersionRecord):
                self.versions_by_id.setdefault(it.version_id, it)
        return PluginVersionsPage(items=converted, total=len(converted))

    async def classify_client_only_jars_by_sha512(
        self, sha512_hashes: list[str]
    ) -> tuple[set[str], dict[str, ModrinthVersionRecord], dict[str, ModrinthProjectMeta]]:
        self.classify_calls.append(list(sha512_hashes))
        return (self.client_only & set(sha512_hashes), self.matched, {})


class _CfResponse:
    def __init__(self, status: int, payload: object | None = None) -> None:
        self.status = status
        self._payload = payload if payload is not None else {}

    async def __aenter__(self) -> _CfResponse:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    async def json(self, content_type: str | None = None) -> object:
        del content_type
        return self._payload


class _CfSession:
    def __init__(self, responses: list[_CfResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def post(self, url: str, **kwargs: object) -> _CfResponse:
        self.calls.append({"url": url, **kwargs})
        return self._responses.pop(0)


@dataclass
class _FakeBackupService:
    events: list[str] = field(default_factory=list)
    pinned: dict[str, bool] = field(default_factory=dict)
    snapshots: dict[str, dict[str, bytes]] = field(default_factory=dict)

    async def create_pinned_backup(
        self, server_id: str, live_dir: Path, *, operation_id: str
    ) -> VerifiedBackupReceipt:
        bid = operation_id
        self.pinned[bid] = False
        snap: dict[str, bytes] = {}
        for rel in ("world/data.txt", "world/level.dat"):
            p = live_dir / rel
            if p.exists():
                snap[rel] = p.read_bytes()
        self.snapshots[bid] = snap
        self.events.append(f"backup_create:{bid}")
        return VerifiedBackupReceipt(backup_id=bid, server_id=server_id, operation_id=operation_id)

    async def restore_backup(self, server_id: str, backup_id: str, live_dir: Path) -> None:
        del server_id
        self.events.append(f"backup_restore:{backup_id}")
        world_dir = live_dir / "world"
        world_dir.mkdir(parents=True, exist_ok=True)
        for rel, data in self.snapshots.get(backup_id, {}).items():
            target = live_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)

    async def set_pinned(self, server_id: str, backup_id: str, pinned: bool) -> None:
        del server_id
        self.pinned[backup_id] = pinned
        self.events.append(f"backup_pin:{backup_id}={pinned}")


@dataclass
class _FakeRuntime:
    events: list[str] = field(default_factory=list)
    running: bool = True
    ready_ok: bool = True

    def runtime_liveness(self) -> RuntimeLiveness:
        return RuntimeLiveness(RuntimeState.RUNNING if self.running else RuntimeState.STOPPED)

    def stop(self, *, expected_identity: str | None = None) -> bool:
        del expected_identity  # This test runtime has no external generation identity.
        self.events.append("runtime_stop")
        self.running = False
        return True

    def start(self) -> bool:
        self.events.append("runtime_start")
        self.running = True
        return True

    def process_alive(self) -> bool:
        return self.running

    def boot_log(self) -> str:
        return '[12:00:00 INFO]: Done (1.0s)! For help, type "help"'

    def last_boot_log(self) -> str:
        return '[12:00:00 INFO]: Done (1.0s)! For help, type "help"'

    def ready(self) -> bool:
        return self.ready_ok

    def is_ready(self) -> bool:
        return self.ready_ok


@dataclass
class _FakeHealthGate:
    passed: bool = True
    failed_step: str | None = None
    reason: str | None = None

    async def evaluate(self) -> HealthGateResult:
        return HealthGateResult(
            passed=self.passed,
            failed_step=self.failed_step
            if self.failed_step is not None
            else (None if self.passed else "nbt_data_version"),
            reason=self.reason,
        )


@dataclass
class _FakeBranchRuntimeService:
    events: list[str] = field(default_factory=list)
    started_requests: list[BranchStartRequest] = field(default_factory=list)
    stopped: list[str] = field(default_factory=list)

    async def start_branch_runtime(self, request: BranchStartRequest) -> BranchStartResult:
        self.events.append(f"branch_start:{request.branch_name}:{request.data_template_id}")
        self.started_requests.append(request)
        return BranchStartResult(
            runtime_id=f"rt-{uuid.uuid4().hex[:8]}",
            server_id=request.server_id,
            branch_name=request.branch_name,
            commit_sha=request.commit_sha or ("a" * 40),
            container_name=f"onx-branch-{request.server_id}-test",
            container_id="cid-1234",
            port_set=HostPortSet(game_port=25610, rcon_port=25611),
            export_path=str(request.server_root),
            data_template_id=request.data_template_id,
            allow_public_test_join=request.allow_public_test_join,
            memory_max_mb=request.requested_memory_mb or 2048,
            cpu_cores=request.requested_cpu_cores or 2,
            uncommitted_changes_warning=False,
        )

    async def stop_branch_runtime(
        self, server_id: str, server_root: str | Path, branch_name: str, **_kwargs: Any
    ) -> None:
        del server_id, server_root
        self.events.append(f"branch_stop:{branch_name}")
        self.stopped.append(branch_name)


@dataclass
class _FakeDataTemplateService:
    layout: HostStateLayout
    events: list[str] = field(default_factory=list)

    async def clone(
        self,
        server_id: str,
        source_root: str | Path,
        template_id: str,
        *,
        session: Any = None,
        **_kwargs: Any,
    ) -> Path:
        del source_root
        self.events.append(f"template_clone:{template_id}")
        tdir = self.layout.data_templates_dir(server_id) / template_id
        tdir.mkdir(parents=True, exist_ok=True)
        (tdir / "world").mkdir(exist_ok=True)
        (tdir / "world" / "mutated_by_test.txt").write_text("mutated", encoding="utf-8")
        if session is not None:
            session.add(
                ServerDataTemplateModel(
                    id=template_id,
                    server_id=server_id,
                    name=template_id,
                    storage_path=str(tdir),
                    total_bytes=7,
                    file_count=1,
                    status="ready",
                )
            )
            await session.flush()
        return tdir


class _FakeLecBuilder:
    def __init__(self, lec_store: LecStore) -> None:
        self._store = lec_store

    async def ensure_lec(self, lec_key: str, *, on_log=None) -> LecBuildResult:
        if on_log is not None:
            await on_log(f"Building {lec_key}")
        staging = self._store.create_staging_dir(lec_key)
        lib = staging / "libraries" / "net" / "fabricmc" / "fabric-loader" / "loader.jar"
        lib.parent.mkdir(parents=True, exist_ok=True)
        lib.write_bytes(b"loader-payload")
        meta = await self._store.publish_staged_entry(staging, lec_key, java_major=21)
        return LecBuildResult(
            lec_key=lec_key,
            entry_dir=self._store.entry_dir(lec_key),
            file_count=meta.file_count,
            total_bytes=meta.total_bytes,
            java_major=meta.java_major,
            metadata=meta,
            unix_args_relpath=None,
        )


@dataclass
class _UpgradeEnv:
    layout: HostStateLayout
    servers_root: Path
    async_factory: async_sessionmaker[Any]
    journal_repo: RefreshJournalRepository
    repo_lease: RepoLeaseManager
    cas: ArtifactCas
    lec_store: LecStore


@pytest.fixture
async def upgrade_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.modules.versioning.application import modpack_upgrade_service as svc_mod
    from app.modules.versioning.infrastructure import lec_builder as lb_mod

    async def _offline_fabric_installer(**_kwargs: object) -> str:
        return "1.0.1"

    monkeypatch.setattr(svc_mod, "resolve_fabric_installer_version", _offline_fabric_installer)
    monkeypatch.setattr(lb_mod, "resolve_fabric_installer_version", _offline_fabric_installer)
    monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
    monkeypatch.setenv("ONX_MASTER_KEK", "7d" * 32)
    _, layout = _make_layout(tmp_path)
    servers_root = tmp_path / "servers"
    servers_root.mkdir(parents=True, exist_ok=True)
    journal_repo = RefreshJournalRepository(layout, session_factory=database.session_factory)
    repo_lease = RepoLeaseManager(locks_dir=layout.locks, session_factory=database.session_factory)
    env = _UpgradeEnv(
        layout=layout,
        servers_root=servers_root,
        async_factory=database.session_factory,
        journal_repo=journal_repo,
        repo_lease=repo_lease,
        cas=ArtifactCas(layout.cas),
        lec_store=LecStore(layout),
    )
    try:
        yield env
    finally:
        journal_repo.close()
        if repo_lease._owned_engine is not None:
            repo_lease._owned_engine.dispose()


async def _seed_orch_server(server_id: str, mode: str, root: Path) -> None:
    await seed_server(
        server_id,
        server_id,
        root,
        mode=mode,
        server_type="fabric",
        minecraft_version="1.20.4",
    )
    async with database.session_factory() as session:
        srv = await session.get(ServerModel, server_id)
        if srv is not None:
            srv.provider = "docker"
            await session.commit()


async def _seed_ready_lec(env: _UpgradeEnv, lec_key: str) -> None:
    staging = env.lec_store.create_staging_dir(lec_key)
    lib_file = (
        staging / "libraries" / "net" / "fabricmc" / "fabric-loader" / "0.16.0" / "loader.jar"
    )
    lib_file.parent.mkdir(parents=True, exist_ok=True)
    lib_file.write_bytes(b"fabric-loader-bytes")
    await env.lec_store.publish_staged_entry(staging, lec_key, java_major=21)
    assert env.lec_store.is_ready(lec_key)


async def _wait_for_operation(operation_id: str, timeout: float = 15.0) -> OperationModel:
    executor = get_operation_service().executor
    assert await executor.wait_for_task(operation_id, timeout_seconds=timeout), (
        f"Operation {operation_id} did not finish"
    )
    async with database.session_factory() as session:
        row = await session.get(OperationModel, operation_id)
    assert row is not None and row.status in ("COMPLETED", "FAILED"), (
        f"Operation {operation_id} did not reach a terminal state: {row!r}"
    )
    return row


def _write_basic_server_tree(root: Path, *, level_bytes: bytes = b"world-v1") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text("motd=P554\n", encoding="utf-8")
    (root / "server.jar").write_bytes(b"server-jar-v1")
    (root / "world").mkdir(exist_ok=True)
    (root / "world" / "level.dat").write_bytes(level_bytes)


@pytest.fixture
async def p55_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    from app.api.v1.routers import modpacks_upgrades as router_mod
    from app.modules.versioning.application import modpack_upgrade_service as svc_mod
    from app.modules.versioning.infrastructure import lec_builder as lb_mod

    async def _offline_fabric_installer(**_kwargs: object) -> str:
        return "1.0.1"

    monkeypatch.setattr(svc_mod, "resolve_fabric_installer_version", _offline_fabric_installer)
    monkeypatch.setattr(lb_mod, "resolve_fabric_installer_version", _offline_fabric_installer)
    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "22" * 32)
    monkeypatch.delenv("ONX_CURSEFORGE_API_KEY", raising=False)

    reset_operation_service()
    await seed_system_state(initialized=True, access_mode="LOCAL", password_configured=True)
    await seed_user("u-p55-owner", "p55owner", role="owner")
    admin_headers = await seed_admin_header("u-p55-admin")

    layout = ensure_host_state_layout()
    cas = ArtifactCas(layout.cas)
    lec_store = LecStore(layout)
    fake_lec_builder = _FakeLecBuilder(lec_store)
    fake_branch_runtime = _FakeBranchRuntimeService()
    fake_backup = _FakeBackupService()
    refresh_options: dict[str, Any] = {"backup_service": fake_backup}
    fake_runtime = _FakeRuntime()
    health_gate_state: dict[str, Any] = {"passed": True, "reason": None}
    download_map: dict[str, bytes] = {}

    async def _fake_download_to_cas(
        url: str,
        target_cas: ArtifactCas,
        *,
        expected_size: int | None = None,
        expected_sha512: str | None = None,
        expected_sha1: str | None = None,
        **_kwargs: Any,
    ) -> VerifiedDownloadResult:
        del expected_size, expected_sha512, expected_sha1
        data = download_map[url]
        sha256, sha512, sha1 = _hashes(data)
        target_cas.put_bytes(data)
        return VerifiedDownloadResult(
            sha256=sha256,
            sha512=sha512,
            sha1=sha1,
            size=len(data),
            final_url=url,
            redirect_count=0,
        )

    fake_modrinth = _FakeModrinth()
    upgrade_service = ModpackUpgradeService(
        layout,
        database.session_factory,
        cas=cas,
        modrinth_client=fake_modrinth,  # type: ignore[arg-type]
        lec_store=lec_store,
        lec_builder=fake_lec_builder,  # type: ignore[arg-type]
        branch_runtime_service=fake_branch_runtime,  # type: ignore[arg-type]
        download_to_cas=_fake_download_to_cas,
    )

    simple_root = tmp_path / "servers" / SIMPLE_SERVER_ID
    adv_root = tmp_path / "servers" / ADV_SERVER_ID
    _write_basic_server_tree(simple_root)
    _write_basic_server_tree(adv_root)

    await seed_server(
        SIMPLE_SERVER_ID,
        "Simple P55",
        simple_root,
        server_type="fabric",
        minecraft_version="1.20.4",
        status="STOPPED",
        mode="simple",
        owner_id="u-p55-owner",
    )
    await seed_server(
        ADV_SERVER_ID,
        "Advanced P55",
        adv_root,
        server_type="fabric",
        minecraft_version="1.20.4",
        status="STOPPED",
        mode="advanced",
        owner_id="u-p55-owner",
    )
    async with database.session_factory() as session:
        for sid in (SIMPLE_SERVER_ID, ADV_SERVER_ID):
            srv = await session.get(ServerModel, sid)
            assert srv is not None
            srv.provider = "docker"
        await session.commit()

    created_repos: list[tuple[RefreshJournalRepository, RepoLeaseManager]] = []

    async def _refresh_factory(server_id: str) -> LiveRefreshService:
        lockfile = LockfileService(layout).read(server_id)
        journal_repo = RefreshJournalRepository(layout, session_factory=database.session_factory)
        repo_lease = RepoLeaseManager(
            locks_dir=layout.locks, session_factory=database.session_factory
        )
        created_repos.append((journal_repo, repo_lease))
        class_c = ClassCSnapshotService(layout, session_factory=database.session_factory)
        clean_export = CleanExportService(layout, cas=cas)

        def _adv_stage(
            staging: Path,
            commit_sha: str,
            *,
            export_id: str,
            fencing_verifier: Any,
        ) -> None:
            del commit_sha
            lf = LockfileService(layout).read(server_id) or lockfile
            assert lf is not None
            dest = clean_export._prepare_destination(staging)
            clean_export._materialize_class_a(dest, lf)
            if lf.lec is not None and lec_store.is_ready(lf.lec.key):
                lec_store.attach_to_target(lf.lec.key, dest)
            for rel, digest in lf.base_overrides.items():
                if cas.has(digest):
                    target_file = dest / rel
                    target_file.parent.mkdir(parents=True, exist_ok=True)
                    with cas.open_blob(digest) as fh:
                        target_file.write_bytes(fh.read())
            (dest / "eula.txt").write_text("eula=true\n", encoding="utf-8")
            (dest / "server.properties").write_text("motd=upgraded\n", encoding="utf-8")
            fencing_verifier()
            fc, tb = clean_export._measure_export(dest)
            clean_export._write_marker(dest, fc, tb, export_id)

        def _reset_main(sid: str, sha: str) -> None:
            router_mod._reset_main_ref_and_sync_state(layout, adv_root, sid, sha)

        return LiveRefreshService(
            layout,
            repository=journal_repo,
            class_c_service=class_c,
            backup_service=refresh_options["backup_service"],
            runtime=fake_runtime,
            stage_export=_adv_stage if server_id == ADV_SERVER_ID else None,
            repo_lease=repo_lease,
            servers_data_dir=tmp_path / "servers",
            reset_main_ref=_reset_main if server_id == ADV_SERVER_ID else None,
        )

    def _health_gate_factory(
        _upgrade: Any, _server: ServerModel, **_kwargs: Any
    ) -> _FakeHealthGate:
        return _FakeHealthGate(
            passed=bool(health_gate_state["passed"]),
            reason=health_gate_state["reason"],
        )

    app, _, _, event_bus = build_test_app()
    app.dependency_overrides[router_mod.get_lec_store] = lambda: lec_store
    app.dependency_overrides[router_mod.get_lec_builder] = lambda: fake_lec_builder
    app.dependency_overrides[router_mod.get_modpack_upgrade_service] = lambda: upgrade_service
    app.dependency_overrides[router_mod.get_upgrade_refresh_service_factory] = (
        lambda: _refresh_factory
    )
    app.dependency_overrides[router_mod.get_upgrade_health_gate_factory] = (
        lambda: _health_gate_factory
    )

    try:
        async with open_test_client(app) as client:
            yield SimpleNamespace(
                client=client,
                headers=admin_headers,
                user={"user_id": "u-p55-owner"},
                tmp_path=tmp_path,
                layout=layout,
                cas=cas,
                lec_store=lec_store,
                lec_builder=fake_lec_builder,
                branch_runtime=fake_branch_runtime,
                backup=fake_backup,
                refresh_options=refresh_options,
                runtime=fake_runtime,
                health_gate_state=health_gate_state,
                download_map=download_map,
                fake_modrinth=fake_modrinth,
                upgrade_service=upgrade_service,
                simple_root=simple_root,
                adv_root=adv_root,
                event_bus=event_bus,
            )
    finally:
        import contextlib

        executor = get_operation_service(event_bus).executor
        pending_tasks: list[asyncio.Task[Any]] = []
        for task in list(executor._running_tasks.values()):
            if not task.done():
                task.cancel()
                pending_tasks.append(task)
        for watcher in list(executor._timeout_watchers.values()):
            if not watcher.done():
                watcher.cancel()
                pending_tasks.append(watcher)
        if pending_tasks:
            with contextlib.suppress(TimeoutError, Exception):
                await asyncio.wait_for(
                    asyncio.gather(*pending_tasks, return_exceptions=True),
                    timeout=5.0,
                )
        executor._running_tasks.clear()
        executor._timeout_watchers.clear()
        for jr, rl in created_repos:
            jr.close()
            if rl._owned_engine is not None:
                rl._owned_engine.dispose()
        reset_operation_service()


# ===========================================================================
# 1. Encrypted Panel Secret Store & CurseForge Adapter
# ===========================================================================


class TestPanelSecretStore:
    def test_master_kek_roundtrip_and_aad(self, tmp_path: Path) -> None:
        kek_file = tmp_path / "master.kek"
        kek_file.write_text("ab" * 32, encoding="ascii")
        os.chmod(kek_file, 0o600)
        settings = _make_settings(tmp_path, master_kek_file=str(kek_file))
        envelope = encrypt_panel_secret(
            CURSEFORGE_API_KEY_NAME, "cf-secret-value", settings=settings
        )
        assert envelope.encryption_mode == ENCRYPTION_MODE_MASTER_KEK
        assert envelope.key_hint == "***...alue"
        assert (
            decrypt_panel_secret(CURSEFORGE_API_KEY_NAME, envelope, settings=settings)
            == "cf-secret-value"
        )

        with pytest.raises(MasterKekVersionMismatchError):
            decrypt_panel_secret(
                CURSEFORGE_API_KEY_NAME,
                dataclasses.replace(envelope, kek_version=99),
                settings=settings,
            )

        tampered = dataclasses.replace(
            envelope,
            ciphertext=envelope.ciphertext[:-1] + bytes([envelope.ciphertext[-1] ^ 0x01]),
        )
        with pytest.raises(ValidationError, match="Unable to decrypt"):
            decrypt_panel_secret(CURSEFORGE_API_KEY_NAME, tampered, settings=settings)

    def test_panel_local_key_created_0600_and_fail_closed(self, tmp_path: Path) -> None:
        settings = _make_settings(tmp_path)
        envelope = encrypt_panel_secret(CURSEFORGE_API_KEY_NAME, "local-secret", settings=settings)
        assert envelope.encryption_mode == ENCRYPTION_MODE_PANEL_LOCAL
        key_path = Path(settings.host_state_dir) / ".onx-integration.key"
        assert key_path.exists()
        if os.name == "posix":
            assert stat.S_IMODE(key_path.stat().st_mode) & 0o077 == 0
        assert (
            decrypt_panel_secret(CURSEFORGE_API_KEY_NAME, envelope, settings=settings)
            == "local-secret"
        )

        if os.name == "posix":
            os.chmod(key_path, 0o644)
            with pytest.raises(SecurityPermissionError):
                encrypt_panel_secret(CURSEFORGE_API_KEY_NAME, "another-secret", settings=settings)

    def test_panel_local_key_non_posix_works_without_fchmod(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure import panel_secret_store

        monkeypatch.setattr(panel_secret_store, "_is_posix_host", lambda: False)
        settings = _make_settings(tmp_path)
        envelope = encrypt_panel_secret(CURSEFORGE_API_KEY_NAME, "win-secret", settings=settings)
        assert envelope.encryption_mode == ENCRYPTION_MODE_PANEL_LOCAL
        assert (
            decrypt_panel_secret(CURSEFORGE_API_KEY_NAME, envelope, settings=settings)
            == "win-secret"
        )

    def test_secret_hint_and_repr_redaction(self, tmp_path: Path) -> None:
        assert make_api_key_hint("abcdefgh") == "***...efgh"
        assert make_api_key_hint("short") == "***"
        assert "abcdefgh" not in make_api_key_hint("abcdefgh")

        settings = _make_settings(tmp_path)
        envelope = encrypt_panel_secret(
            CURSEFORGE_API_KEY_NAME, "super-secret-key", settings=settings
        )
        assert "super-secret-key" not in repr(envelope)
        assert "***REDACTED***" in repr(envelope)

        app_settings = AppSettings(curseforge_api_key="super-secret-key")
        assert "super-secret-key" not in repr(app_settings)

    @pytest.mark.asyncio
    async def test_db_lifecycle_env_fallback_and_precedence(self, tmp_path: Path) -> None:
        base_settings = _make_settings(tmp_path)
        env_settings = _make_settings(tmp_path, curseforge_api_key="env-secret-5678")

        # 1. Initially unconfigured
        async with database.session_factory() as session:
            none_status = await get_panel_secret_status(
                session, CURSEFORGE_API_KEY_NAME, settings=base_settings
            )
            assert none_status.configured is False
            assert none_status.source == "none"
            assert none_status.hint is None
            assert await resolve_curseforge_api_key(session, settings=base_settings) is None

            # 2. Env fallback when DB has no row
            env_status = await get_panel_secret_status(
                session, CURSEFORGE_API_KEY_NAME, settings=env_settings
            )
            assert env_status.configured is True
            assert env_status.source == "env"
            assert env_status.hint == "***...5678"
            assert (
                await resolve_curseforge_api_key(session, settings=env_settings)
                == "env-secret-5678"
            )

        # 3. DB row takes precedence over env and redacts repr
        async with database.session_factory() as session:
            panel_status = await set_panel_secret(
                session, CURSEFORGE_API_KEY_NAME, "panel-wins-9999", settings=env_settings
            )
            assert panel_status.configured is True
            assert panel_status.source == "panel"
            assert panel_status.hint == "***...9999"
            fetched = await get_panel_secret_status(
                session, CURSEFORGE_API_KEY_NAME, settings=env_settings
            )
            assert fetched.source == "panel"
            assert "panel-wins-9999" not in repr(fetched)
            assert (
                await resolve_curseforge_api_key(session, settings=env_settings)
                == "panel-wins-9999"
            )

        # 4. Delete falls back to env
        async with database.session_factory() as session:
            assert await delete_panel_secret(session, CURSEFORGE_API_KEY_NAME) is True
            after_del = await get_panel_secret_status(
                session, CURSEFORGE_API_KEY_NAME, settings=env_settings
            )
            assert after_del.source == "env"


class TestCurseForgeAdapter:
    @pytest.mark.asyncio
    async def test_missing_api_key_is_409(self, tmp_path: Path) -> None:
        archive = _write_cf_zip(tmp_path / "pack.zip", _cf_manifest())
        with pytest.raises(CurseForgeApiKeyMissingError) as exc:
            await parse_curseforge_zip(archive, api_key="   ")
        assert exc.value.http_status == 409

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [401, 403])
    async def test_rejected_api_key_is_409(self, tmp_path: Path, status: int) -> None:
        archive = _write_cf_zip(tmp_path / "pack.zip", _cf_manifest())
        session = _CfSession([_CfResponse(status)])
        with pytest.raises(CurseForgeApiKeyMissingError) as exc:
            await parse_curseforge_zip(archive, api_key="bad-key", cf_http_client=session)
        assert exc.value.http_status == 409

    @pytest.mark.asyncio
    @pytest.mark.parametrize("version", ["1.20.2", "1.16.5"])
    async def test_forge_range_rejected(self, tmp_path: Path, version: str) -> None:
        archive = _write_cf_zip(tmp_path / "forge.zip", _cf_manifest(mc=version))
        with pytest.raises(UnsupportedForgeVersionError):
            await parse_curseforge_zip(archive, api_key="key")

    @pytest.mark.asyncio
    async def test_null_download_url_becomes_blocker(self, tmp_path: Path) -> None:
        data = b"blocked-file"
        archive = _write_cf_zip(tmp_path / "blocked.zip", _cf_manifest(files=((10, 100, True),)))
        session = _CfSession(
            [_CfResponse(200, {"data": [_cf_meta(100, "blocked.jar", data, download_url=None)]})]
        )
        plan, blobs = await parse_curseforge_zip(archive, api_key="key", cf_http_client=session)
        assert blobs == {}
        assert plan.files == ()
        assert len(plan.manual_blockers) == 1
        blocker = plan.manual_blockers[0]
        assert blocker.blocker_type == "manual_download_required"
        assert blocker.reason == "download_url_null"
        assert blocker.path == "mods/blocked.jar"
        assert blocker.expected_size == len(data)
        assert blocker.expected_sha1 == _sha1(data)
        assert blocker.webpage_url.endswith("/projects/10/files/100")
        assert plan.has_unresolved_blockers is True

    @pytest.mark.asyncio
    async def test_happy_parse_reuses_override_rules(self, tmp_path: Path) -> None:
        data = b"mod-data"
        archive = _write_cf_zip(
            tmp_path / "pack.zip",
            _cf_manifest(files=((10, 100, True),)),
            {
                "overrides/config/a.toml": b"a-value",
                "overrides/config/b.toml": b"b-value",
                "overrides/mods/ov.jar": b"ov",
                "overrides/run.sh": b"#!/bin/sh\n",
            },
        )
        session = _CfSession([_CfResponse(200, {"data": [_cf_meta(100, "foo.jar", data)]})])
        plan, blobs = await parse_curseforge_zip(
            archive, api_key="key", cf_http_client=session, modrinth_client=_FakeModrinth()
        )
        assert plan.source == "curseforge"
        assert plan.mc_version == "1.20.1"
        assert plan.loader_id == "forge"
        assert plan.loader_version == "47.2.0"
        assert plan.version_label == "CF Pack"
        assert [f.path for f in plan.files] == ["mods/foo.jar"]
        assert plan.files[0].origin == Origin.CURSEFORGE_UNCLASSIFIED
        assert plan.files[0].downloads == (CF_CDN,)
        assert plan.files[0].sha512 is None
        assert blobs["config/a.toml"] == b"a-value"
        assert blobs["config/b.toml"] == b"b-value"
        assert blobs["mods/ov.jar"] == b"ov"
        assert "run.sh" in plan.discarded_paths

    @pytest.mark.asyncio
    async def test_optional_disabled_and_enabled_edge_cases(self, tmp_path: Path) -> None:
        opt_data = b"optional-data"
        archive_opt = _write_cf_zip(
            tmp_path / "optional.zip", _cf_manifest(files=((10, 100, False),))
        )
        session_opt = _CfSession([_CfResponse(200, {"data": [_cf_meta(100, "opt.jar", opt_data)]})])
        plan_disabled, _ = await parse_curseforge_zip(
            archive_opt,
            api_key="key",
            cf_http_client=session_opt,
            install_optional_server_files=False,
        )
        assert plan_disabled.skipped_optional_files == ("mods/opt.jar",)
        assert plan_disabled.files == ()

        big_size = 17 * 1024 * 1024
        manifest = _cf_manifest(files=((10, 100, False), (20, 200, True)))
        archive_edge = tmp_path / "cf-edge.zip"
        with zipfile.ZipFile(archive_edge, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("manifest.json", json.dumps(manifest).encode("utf-8"))
            dir_info = zipfile.ZipInfo("overrides/config")
            dir_info.external_attr = (stat.S_IFDIR | 0o755) << 16
            zf.writestr(dir_info, b"")
            zf.writestr("overrides/resourcepacks/big.zip", b"P" * big_size)

        session_edge = _CfSession(
            [
                _CfResponse(
                    200,
                    {
                        "data": [
                            _cf_meta(100, "opt.jar", opt_data),
                            _cf_meta(200, "readme.txt", b"readme"),
                        ]
                    },
                )
            ]
        )
        plan, blobs = await parse_curseforge_zip(
            archive_edge,
            api_key="key",
            cf_http_client=session_edge,
            install_optional_server_files=True,
        )
        assert [f.path for f in plan.files] == ["mods/opt.jar"]
        assert plan.files[0].optional is True
        assert plan.files[0].env_server == "optional"
        assert "mods/readme.txt" in plan.discarded_paths
        assert "skipped_path:mods/readme.txt" in plan.warnings
        assert len(blobs["resourcepacks/big.zip"]) == big_size
        assert "config" not in blobs

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_cdn_401_becomes_blocker(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        plan = InstallPlan(
            source="curseforge",
            project_id="local",
            version_id="local",
            version_label="Pack",
            index_sha256="a" * 64,
            mc_version="1.20.1",
            loader_id="forge",
            loader_version="47.2.0",
            files=(
                InstallPlanFile(
                    path="mods/blocked.jar",
                    sha1="b" * 40,
                    size=10,
                    downloads=(CF_CDN,),
                    origin=Origin.CURSEFORGE_UNCLASSIFIED,
                ),
            ),
            overrides=(),
        )

        async def fake_download(*_args: object, **_kwargs: object) -> object:
            raise DownloadError(CF_CDN, 401)

        monkeypatch.setattr(curseforge_adapter, "download_verified_to_cas", fake_download)
        updated, downloaded = await download_curseforge_plan_files(
            plan, ArtifactCas(tmp_path / "cas")
        )
        assert downloaded == {}
        assert updated.files == ()
        assert len(updated.manual_blockers) == 1
        assert updated.manual_blockers[0].reason == "cdn_http_401"
        assert updated.manual_blockers[0].blocker_type == "manual_download_required"

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_client_only_filter_and_origins(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client_data = b"client-jar"
        matched_data = b"matched-jar"
        unknown_data = b"unknown-jar"
        plan = InstallPlan(
            source="curseforge",
            project_id="local",
            version_id="local",
            version_label="Pack",
            index_sha256="a" * 64,
            mc_version="1.20.1",
            loader_id="forge",
            loader_version="47.2.0",
            files=tuple(
                InstallPlanFile(
                    path=f"mods/{name}.jar",
                    sha1=_sha1(data),
                    size=len(data),
                    downloads=(f"https://edge.forgecdn.net/files/{name}.jar",),
                    origin=Origin.CURSEFORGE_UNCLASSIFIED,
                )
                for name, data in (
                    ("client", client_data),
                    ("matched", matched_data),
                    ("unknown", unknown_data),
                )
            ),
            overrides=(),
        )

        async def fake_download(
            url: str, _cas: ArtifactCas, **_kwargs: object
        ) -> VerifiedDownloadResult:
            data = {
                "https://edge.forgecdn.net/files/client.jar": client_data,
                "https://edge.forgecdn.net/files/matched.jar": matched_data,
                "https://edge.forgecdn.net/files/unknown.jar": unknown_data,
            }[url]
            return VerifiedDownloadResult(
                sha256=_sha256(data),
                sha512=_sha512(data),
                sha1=_sha1(data),
                size=len(data),
                final_url=CF_CDN,
                redirect_count=0,
            )

        record = ModrinthVersionRecord(
            version_id="ver-1",
            project_id="proj-1",
            name="Matched",
            version_number="1.0",
            version_type="release",
            game_versions=("1.20.1",),
            loaders=("forge",),
            environment="server_only",
            files=(),
            dependencies=(),
        )
        fake_client = _FakeModrinth(
            client_only={_sha512(client_data)},
            matched={_sha512(matched_data): record},
        )
        monkeypatch.setattr(curseforge_adapter, "download_verified_to_cas", fake_download)
        updated, downloaded = await download_curseforge_plan_files(
            plan,
            ArtifactCas(tmp_path / "cas"),
            modrinth_client=fake_client,  # type: ignore[arg-type]
        )
        assert len(downloaded) == 3
        assert [f.path for f in updated.files] == ["mods/matched.jar", "mods/unknown.jar"]
        matched = next(f for f in updated.files if f.path == "mods/matched.jar")
        assert matched.origin == Origin.CURSEFORGE
        assert matched.project_id == "proj-1"
        assert matched.version_id == "ver-1"
        unknown = next(f for f in updated.files if f.path == "mods/unknown.jar")
        assert unknown.origin == Origin.CURSEFORGE_UNCLASSIFIED
        assert unknown.project_id is None
        assert unknown.version_id is None
        assert updated.skipped_client_files == ("mods/client.jar",)
        assert updated.skipped_client_override_jars == ("mods/client.jar",)
        assert "skipped_client_override_jar:mods/client.jar" in updated.warnings


@_POSIX_ONLY
class TestManualDownloadUpload:
    def _plan(self, data: bytes) -> InstallPlan:
        return InstallPlan(
            source="curseforge",
            project_id="local",
            version_id="local",
            version_label="Pack",
            index_sha256="a" * 64,
            mc_version="1.20.1",
            loader_id="forge",
            loader_version="47.2.0",
            files=(),
            overrides=(),
            manual_blockers=(
                ManualDownloadBlocker(
                    path="mods/manual.jar",
                    filename="manual.jar",
                    project_id=10,
                    file_id=100,
                    webpage_url="https://www.curseforge.com/projects/10/files/100",
                    expected_size=len(data),
                    expected_sha1=_sha1(data),
                    reason="download_url_null",
                ),
            ),
        )

    @pytest.mark.asyncio
    async def test_wrong_size_and_sha1_rejected(self, tmp_path: Path) -> None:
        data = b"manual-data"
        plan = self._plan(data)
        cas = ArtifactCas(tmp_path / "cas")
        with pytest.raises(CorruptedDownloadError):
            await resolve_manual_download_upload(
                plan, path="mods/manual.jar", data=b"short", cas=cas
            )
        with pytest.raises(CorruptedDownloadError):
            await resolve_manual_download_upload(
                plan, path="mods/manual.jar", data=b"MANUAL-DATA", cas=cas
            )
        assert not cas.has(_sha256(data))
        assert plan.has_unresolved_blockers is True

    @pytest.mark.asyncio
    async def test_valid_upload_clears_blocker_and_stores(self, tmp_path: Path) -> None:
        data = b"manual-data"
        plan = self._plan(data)
        cas = ArtifactCas(tmp_path / "cas")
        updated, result = await resolve_manual_download_upload(
            plan, path="mods/manual.jar", data=data, cas=cas
        )
        assert result is not None
        assert result.sha256 == _sha256(data)
        assert cas.has(_sha256(data))
        assert updated.has_unresolved_blockers is False
        assert updated.manual_blockers[0].resolved is True
        assert updated.manual_blockers[0].resolved_sha256 == _sha256(data)
        assert [f.path for f in updated.files] == ["mods/manual.jar"]
        assert updated.files[0].origin == Origin.CURSEFORGE_UNCLASSIFIED

    @pytest.mark.asyncio
    async def test_client_only_upload_is_dropped(self, tmp_path: Path) -> None:
        data = b"client-only-upload"
        plan = self._plan(data)
        cas = ArtifactCas(tmp_path / "cas")
        updated, result = await resolve_manual_download_upload(
            plan,
            path="mods/manual.jar",
            data=data,
            cas=cas,
            modrinth_client=_FakeModrinth(client_only={_sha512(data)}),  # type: ignore[arg-type]
        )
        assert result is None
        assert updated.manual_blockers[0].resolved is True
        assert updated.files == ()
        assert not cas.has(_sha256(data))
        assert updated.skipped_client_files == ("mods/manual.jar",)
        assert updated.skipped_client_override_jars == ("mods/manual.jar",)
        assert "skipped_client_override_jar:mods/manual.jar" in updated.warnings

    @pytest.mark.asyncio
    async def test_wrong_lookup_and_missing_selector(self, tmp_path: Path) -> None:
        data = b"manual-data"
        plan = self._plan(data)
        cas = ArtifactCas(tmp_path / "cas")
        with pytest.raises(ValidationError):
            await resolve_manual_download_upload(plan, data=data, cas=cas)
        with pytest.raises(NotFoundError):
            await resolve_manual_download_upload(plan, file_id=999, data=data, cas=cas)


# ===========================================================================
# 2. Modpack Parser, Archive Quarantine & Lockfile Builder
# ===========================================================================


class TestModpackParserAndQuarantine:
    @pytest.mark.asyncio
    async def test_mrpack_happy_path_and_lockfile_roundtrip(self, tmp_path: Path) -> None:
        index_data = b"downloaded-mod-content"
        index = _mrpack_index(
            files=[
                _mrpack_entry("mods/mod.jar", index_data),
                {
                    **_mrpack_entry("mods/optional.jar", b"optional"),
                    "env": {"server": "optional"},
                },
            ]
        )
        archive = _write_mrpack(
            tmp_path / "pack.mrpack",
            index,
            {
                "overrides/config/a.toml": b"from-overrides",
                "server-overrides/config/a.toml": b"from-server-overrides",
                "overrides/config/b.toml": b"b-value",
                "overrides/mods/ov.jar": b"override-jar",
                "overrides/server-icon.png": b"png",
                "overrides/run.sh": b"#!/bin/sh\n",
                "client-overrides/config/c.toml": b"client-only",
            },
        )
        fake = _FakeModrinth()
        plan, override_blobs = await parse_mrpack(archive, modrinth_client=fake)  # type: ignore[arg-type]

        assert plan.source == "modrinth"
        assert plan.mc_version == "1.20.1"
        assert plan.loader_id == "fabric"
        assert plan.loader_version == "0.15.11"
        assert plan.version_label == "Test Pack"
        assert [f.path for f in plan.files] == ["mods/mod.jar", "mods/optional.jar"]
        assert plan.files[1].optional is True
        assert "overrides/config/a.toml" not in override_blobs
        assert override_blobs["config/a.toml"] == b"from-server-overrides"
        assert override_blobs["config/b.toml"] == b"b-value"
        assert override_blobs["mods/ov.jar"] == b"override-jar"
        assert "server-icon.png" not in override_blobs
        assert "config/c.toml" not in override_blobs
        assert "run.sh" in plan.discarded_paths
        assert len(fake.classify_calls) == 1

        if os.name != "posix":
            return

        cas = ArtifactCas(tmp_path / "cas")
        downloaded = {}
        for path_key, raw_data in (
            ("mods/mod.jar", index_data),
            ("mods/optional.jar", b"optional"),
        ):
            cas.put_bytes(raw_data)
            downloaded[path_key] = VerifiedDownloadResult(
                sha256=_sha256(raw_data),
                sha512=_sha512(raw_data),
                sha1=_sha1(raw_data),
                size=len(raw_data),
                final_url=MODRINTH_CDN,
                redirect_count=0,
            )
        lockfile = build_lockfile_from_install_plan(
            plan,
            cas=cas,
            downloaded_files=downloaded,
            override_blobs=override_blobs,
        )
        assert lockfile.format == 2
        assert lockfile.modpack is not None
        assert lockfile.modpack.source == "modrinth"
        assert lockfile.base_overrides["config/a.toml"] == _sha256(b"from-server-overrides")
        assert lockfile.base_overrides["config/b.toml"] == _sha256(b"b-value")
        assert "server-icon.png" not in lockfile.base_overrides
        files_by_path = {f.path: f for f in lockfile.files}
        assert files_by_path["mods/mod.jar"].origin == Origin.MODRINTH
        assert files_by_path["mods/ov.jar"].origin == Origin.OVERRIDE
        assert cas.has(files_by_path["mods/ov.jar"].sha256)

        parsed = parse_lockfile(dump_lockfile(lockfile))
        assert dict(parsed.base_overrides) == dict(lockfile.base_overrides)
        assert [f.path for f in parsed.files] == [f.path for f in lockfile.files]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "index",
        [
            _mrpack_index(format_version=2),
            _mrpack_index(game="not-minecraft"),
            _mrpack_index(dependencies={"minecraft": "1.20.1"}),
            _mrpack_index(
                dependencies={"minecraft": "1.20.1", "fabric-loader": "0.15.11", "forge": "47.2.0"}
            ),
        ],
    )
    async def test_mrpack_structure_failures(self, tmp_path: Path, index: dict[str, Any]) -> None:
        archive = _write_mrpack(tmp_path / "bad.mrpack", index)
        with pytest.raises(ModpackFormatError):
            await parse_mrpack(archive, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_forge_mc_version_boundaries(self, tmp_path: Path) -> None:
        validate_forge_mc_version("1.17.1")
        validate_forge_mc_version("1.20.1")
        for bad in ("1.16.5", "1.20.2", "1.21.4"):
            with pytest.raises(UnsupportedForgeVersionError):
                validate_forge_mc_version(bad)
            archive = _write_mrpack(
                tmp_path / f"forge-{bad}.mrpack",
                _mrpack_index(dependencies={"minecraft": bad, "forge": "47.2.0"}),
            )
            with pytest.raises(UnsupportedForgeVersionError):
                await parse_mrpack(archive, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]

        for good in ("1.17.1", "1.20.1"):
            archive = _write_mrpack(
                tmp_path / f"forge-{good}.mrpack",
                _mrpack_index(dependencies={"minecraft": good, "forge": "47.2.0"}),
            )
            plan, _ = await parse_mrpack(archive, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]
            assert plan.loader_id == "forge"
            assert plan.mc_version == good

    @pytest.mark.asyncio
    async def test_index_dedicated_filter_and_environment_authority(self, tmp_path: Path) -> None:
        index = _mrpack_index(
            files=[
                {**_mrpack_entry("mods/client.jar", b"client"), "env": {"server": "unsupported"}},
                {**_mrpack_entry("mods/optional.jar", b"optional"), "env": {"server": "optional"}},
                {**_mrpack_entry("mods/required.jar", b"required"), "env": {"server": "required"}},
            ]
        )
        archive = _write_mrpack(tmp_path / "filter.mrpack", index)
        fake_no_opt = _FakeModrinth()
        plan, _ = await parse_mrpack(
            archive,
            install_optional_server_files=False,
            modrinth_client=fake_no_opt,  # type: ignore[arg-type]
        )
        assert plan.skipped_client_files == ("mods/client.jar",)
        assert plan.skipped_optional_files == ("mods/optional.jar",)
        assert [f.path for f in plan.files] == ["mods/required.jar"]
        assert fake_no_opt.classify_calls == [[_sha512(b"required")]]

        fake_with_opt = _FakeModrinth()
        plan_opt, _ = await parse_mrpack(
            archive,
            install_optional_server_files=True,
            modrinth_client=fake_with_opt,  # type: ignore[arg-type]
        )
        optional = next(f for f in plan_opt.files if f.path == "mods/optional.jar")
        assert optional.optional is True
        assert optional.env_server == "optional"
        assert set(fake_with_opt.classify_calls[0]) == {_sha512(b"optional"), _sha512(b"required")}

    @pytest.mark.asyncio
    async def test_mrpack_filters_client_only_index_jars_even_when_env_server_required(
        self, tmp_path: Path
    ) -> None:
        """Fabulously Optimized scenario: env.server='required' on all entries."""
        jars = {
            "e4mc": b"e4mc-jar",
            "controlify": b"controlify-jar",
            "entityculling": b"entityculling-jar",
            "zoomify": b"zoomify-jar",
            "sodium": b"sodium-jar",
            "lithium": b"lithium-server-jar",
        }
        both_env = {"client": "required", "server": "required"}
        index = _mrpack_index(
            name="Fabulously Optimized",
            files=[{**_mrpack_entry(f"mods/{k}.jar", v), "env": both_env} for k, v in jars.items()],
        )
        archive = _write_mrpack(tmp_path / "fo.mrpack", index)
        fake = _FakeModrinth(client_only={_sha512(v) for k, v in jars.items() if k != "lithium"})
        plan, _ = await parse_mrpack(archive, modrinth_client=fake)  # type: ignore[arg-type]
        assert len(fake.classify_calls) == 1
        assert [f.path for f in plan.files] == ["mods/lithium.jar"]
        assert list(plan.skipped_client_files) == [
            "mods/controlify.jar",
            "mods/e4mc.jar",
            "mods/entityculling.jar",
            "mods/sodium.jar",
            "mods/zoomify.jar",
        ]
        assert "client_heavy_modpack_detected:5/6" in plan.warnings

    @pytest.mark.asyncio
    async def test_mrpack_transient_modrinth_error_warns_without_crashing(
        self, tmp_path: Path
    ) -> None:
        class _TransientFailingModrinth:
            async def classify_client_only_jars_by_sha512(self, _hashes: list[str]) -> tuple:
                raise DownloadError("https://api.modrinth.com/v2/version_files", 503)

        archive = _write_mrpack(
            tmp_path / "transient.mrpack",
            _mrpack_index(files=[_mrpack_entry("mods/some-mod.jar", b"jar-bytes")]),
        )
        plan, _ = await parse_mrpack(archive, modrinth_client=_TransientFailingModrinth())  # type: ignore[arg-type]
        assert [f.path for f in plan.files] == ["mods/some-mod.jar"]
        assert "modrinth_client_check_unavailable" in plan.warnings

    @pytest.mark.asyncio
    async def test_override_client_only_jar_is_dropped(self, tmp_path: Path) -> None:
        jar = b"client-only-jar-bytes"
        archive = _write_mrpack(
            tmp_path / "override.mrpack",
            _mrpack_index(),
            {
                "overrides/mods/client.jar": jar,
                "overrides/mods/server.jar": b"server-jar",
                "overrides/plugins/plugin.jar": b"plugin-jar",
            },
        )
        fake = _FakeModrinth(client_only={_sha512(jar)})
        plan, blobs = await parse_mrpack(archive, modrinth_client=fake)  # type: ignore[arg-type]
        assert plan.skipped_client_override_jars == ("mods/client.jar",)
        assert "mods/client.jar" not in blobs
        assert "mods/server.jar" in blobs
        assert "plugins/plugin.jar" in blobs
        assert all(o.path != "mods/client.jar" for o in plan.overrides)

    @pytest.mark.parametrize(
        "member",
        ["../evil.txt", "/etc/passwd", "cafe\u0301.txt", "dir\\evil.txt", "dir:evil"],
    )
    def test_quarantine_rejects_invalid_paths(self, tmp_path: Path, member: str) -> None:
        archive = _write_zip(tmp_path / "bad-path.zip", {member: b"x"})
        with zipfile.ZipFile(archive, "r") as zf, pytest.raises(ModpackFormatError):
            validate_archive_quarantine(zf)

    def test_quarantine_security_limits_and_collisions(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Raw backslash via orig_filename
        archive_orig = _write_zip(tmp_path / "orig.zip", {"dir/evil.txt": b"x"})
        with zipfile.ZipFile(archive_orig, "r") as zf:
            zf.infolist()[0].orig_filename = "dir\\evil.txt"
            with pytest.raises(ModpackFormatError):
                validate_archive_quarantine(zf)

        # Symlink member
        archive_sym = tmp_path / "symlink.zip"
        with zipfile.ZipFile(archive_sym, "w") as zf:
            info = zipfile.ZipInfo("link")
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, b"../target")
        with zipfile.ZipFile(archive_sym, "r") as zf, pytest.raises(ModpackFormatError):
            validate_archive_quarantine(zf)

        # High ratio large member rejected, small member accepted
        archive_bomb = _write_zip(
            tmp_path / "bomb.zip", {"big.bin": b"\x00" * (17 * 1024 * 1024)}
        )
        with zipfile.ZipFile(archive_bomb, "r") as zf, pytest.raises(ModpackFormatError):
            validate_archive_quarantine(zf)

        archive_small = _write_zip(tmp_path / "small.zip", {"small.bin": b"\x00" * (1024 * 1024)})
        with zipfile.ZipFile(archive_small, "r") as zf:
            validate_archive_quarantine(zf)

        # Casefold collision
        archive_case = _write_zip(
            tmp_path / "case.zip", {"mods/Mod.jar": b"a", "mods/mod.jar": b"b"}
        )
        with zipfile.ZipFile(archive_case, "r") as zf, pytest.raises(CaseCollisionError):
            validate_archive_quarantine(zf)

        # Declared size spoof
        archive_spoof = _write_zip(tmp_path / "spoof.zip", {"file.txt": b"x" * 10})
        with zipfile.ZipFile(archive_spoof, "r") as zf:
            info = zf.getinfo("file.txt")
            info.file_size = 5
            with pytest.raises(ModpackFormatError):
                read_zip_member_bounded(zf, info)

        # Total size and entry count limits
        monkeypatch.setattr(modpack_parser, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 10)
        archive_large = _write_zip(tmp_path / "large.zip", {"file.bin": b"x" * 11})
        with zipfile.ZipFile(archive_large, "r") as zf, pytest.raises(ModpackFormatError):
            validate_archive_quarantine(zf)
        monkeypatch.undo()

        monkeypatch.setattr(modpack_parser, "MAX_ARCHIVE_ENTRIES", 2)
        archive_many = _write_zip(
            tmp_path / "many.zip", {"a.txt": b"a", "b.txt": b"b", "c.txt": b"c"}
        )
        with zipfile.ZipFile(archive_many, "r") as zf, pytest.raises(ModpackFormatError):
            validate_archive_quarantine(zf)

    def test_target_path_classification_and_size_rules(self) -> None:
        for prefix in FORBIDDEN_PREFIXES:
            with pytest.raises(ModpackFormatError):
                classify_and_validate_target_path(f"{prefix}/file.txt", 10)
        with pytest.raises(ModpackFormatError):
            classify_and_validate_target_path("onx-jars.lock.json", 10)

        for name in sorted(DISCARDED_ROOT_FILES):
            assert classify_and_validate_target_path(name, 10) == "DISCARD"

        for hostile in (
            "config/x.jar",
            "plugins/sub/x.jar",
            "resourcepacks/x.jar",
            "kubejs/x.class",
            "tools/x.sh",
            "tools/x.dll",
            "tools/x.ps1",
        ):
            with pytest.raises(HostileExecutableError):
                classify_and_validate_target_path(hostile, 10)

        for path, expected in (
            ("mods/x.jar", "A-JAR"),
            ("mods/sub/x.jar", "A-JAR"),
            ("plugins/x.jar", "A-JAR"),
            ("root.jar", "A-JAR"),
            ("config/x.toml", "B"),
            ("resourcepacks/pack.zip", "A-CAS"),
        ):
            assert classify_and_validate_target_path(path, 100) == expected

        with pytest.raises(OversizedGitTrackedFileError) as exc:
            classify_and_validate_target_path("server-icon.png", 1024 * 1024 + 1)
        assert exc.value.http_status == 413
        with pytest.raises(OversizedGitTrackedFileError):
            classify_and_validate_target_path("config/big.toml", 16 * 1024 * 1024 + 1)
        assert (
            classify_and_validate_target_path("config/medium.toml", 2 * 1024 * 1024)
            == "B-ROUTED-CAS"
        )
        assert classify_and_validate_target_path("config/small.toml", 100) == "B"

    @pytest.mark.asyncio
    async def test_extract_overrides_posix_and_non_posix_and_symlink_escape(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        archive = _write_mrpack(
            tmp_path / "extract.mrpack",
            _mrpack_index(),
            {
                "overrides/config/foo.toml": b"value",
                "server-overrides/config/foo.toml": b"server-value",
            },
        )
        plan, _ = await parse_mrpack(archive, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]

        # Happy path
        dest_ok = tmp_path / "dest-ok"
        with zipfile.ZipFile(archive, "r") as zf:
            written = extract_overrides_safely(zf, plan.overrides, dest_ok)
        assert written
        assert (dest_ok / "config" / "foo.toml").read_bytes() == b"server-value"

        # Symlink escape rejected (skipped cleanly on Windows without symlink privilege)
        dest_bad = tmp_path / "dest-bad"
        dest_bad.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        try:
            (dest_bad / "config").symlink_to(outside, target_is_directory=True)
            symlink_ready = True
        except OSError:
            symlink_ready = False
        if symlink_ready:
            with zipfile.ZipFile(archive, "r") as zf, pytest.raises(SymlinkEscapeError):
                extract_overrides_safely(zf, plan.overrides, dest_bad)

        # Non-POSIX branch (happy + symlink escape)
        monkeypatch.setattr(modpack_parser, "_is_posix_host", lambda: False)
        dest_nt = tmp_path / "dest-nt"
        with zipfile.ZipFile(archive, "r") as zf:
            written_nt = extract_overrides_safely(zf, plan.overrides, dest_nt)
        assert written_nt
        assert (dest_nt / "config" / "foo.toml").read_bytes() == b"server-value"
        if symlink_ready:
            with zipfile.ZipFile(archive, "r") as zf, pytest.raises(SymlinkEscapeError):
                extract_overrides_safely(zf, plan.overrides, dest_bad)

    @pytest.mark.asyncio
    async def test_class_a_overrides_over_16_mib_and_index_discard_paths(
        self, tmp_path: Path
    ) -> None:
        big_size = 17 * 1024 * 1024
        archive = tmp_path / "large-class-a.mrpack"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("modrinth.index.json", json.dumps(_mrpack_index()).encode("utf-8"))
            zf.writestr("overrides/mods/big.jar", b"J" * big_size)
            zf.writestr("overrides/resourcepacks/big.zip", b"R" * big_size)

        plan, blobs = await parse_mrpack(archive, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]
        by_path = {ov.path: ov for ov in plan.overrides}
        assert by_path["mods/big.jar"].classification == "A-JAR"
        assert by_path["mods/big.jar"].size == big_size
        assert by_path["resourcepacks/big.zip"].classification == "A-CAS"
        assert by_path["resourcepacks/big.zip"].size == big_size
        assert len(blobs["mods/big.jar"]) == big_size
        assert len(blobs["resourcepacks/big.zip"]) == big_size

        dest = tmp_path / "dest-big"
        with zipfile.ZipFile(archive, "r") as zf:
            written = extract_overrides_safely(zf, plan.overrides, dest)
        assert len(written) == 2
        assert (dest / "mods" / "big.jar").stat().st_size == big_size
        assert (dest / "resourcepacks" / "big.zip").stat().st_size == big_size

        # Index discard and skip paths omitted from plan.files
        index = _mrpack_index(
            files=[
                _mrpack_entry("mods/kept.jar", b"kept"),
                _mrpack_entry("run.sh", b"#!/bin/sh\n"),
                _mrpack_entry("eula.txt", b"eula=true\n"),
                _mrpack_entry("world/level.dat", b"world-data"),
            ]
        )
        archive_disc = _write_mrpack(tmp_path / "discard-skip.mrpack", index)
        plan_disc, _ = await parse_mrpack(archive_disc, modrinth_client=_FakeModrinth())  # type: ignore[arg-type]
        assert [f.path for f in plan_disc.files] == ["mods/kept.jar"]
        assert plan_disc.discarded_paths == ("eula.txt", "run.sh", "world/level.dat")
        assert "skipped_path:world/level.dat" in plan_disc.warnings


class TestLockfileBuilder:
    @_POSIX_ONLY
    def test_base_override_store_validation_and_unresolved_blocker_refusal(
        self, tmp_path: Path
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        stored = store_base_overrides_in_cas(
            cas, {"config/a.toml": b"value", "config/b.toml": b"other"}
        )
        assert list(stored) == sorted(stored)
        assert stored["config/a.toml"] == _sha256(b"value")
        with pytest.raises(ModpackFormatError):
            store_base_overrides_in_cas(cas, {"mods/x.jar": b"jar"})
        with pytest.raises(OversizedGitTrackedFileError):
            store_base_overrides_in_cas(cas, {"config/large.toml": b"x" * (1024 * 1024 + 1)})

        blocked = InstallPlan(
            source="curseforge",
            project_id="local",
            version_id="local",
            version_label="Pack",
            index_sha256="a" * 64,
            mc_version="1.20.1",
            loader_id="forge",
            loader_version="47.2.0",
            files=(),
            overrides=(),
            manual_blockers=(ManualDownloadBlocker(path="mods/x.jar", filename="x.jar"),),
        )
        with pytest.raises(ManualDownloadRequiredError):
            build_lockfile_from_install_plan(
                blocked, cas=cas, downloaded_files={}, override_blobs={}
            )

    def test_advance_base_overrides_per_file(self) -> None:
        current = {
            "a.toml": "1" * 64,
            "b.toml": "2" * 64,
            "c.toml": "3" * 64,
            "d.toml": "4" * 64,
        }
        target = {
            "a.toml": "9" * 64,
            "b.toml": "8" * 64,
            "c.toml": "7" * 64,
            "e.toml": "6" * 64,
        }
        result = advance_base_overrides_per_file(
            current,
            target,
            resolved_paths={"a.toml", "c.toml", "e.toml"},
            removed_paths={"d.toml"},
        )
        assert result == {
            "a.toml": "9" * 64,
            "b.toml": "2" * 64,
            "c.toml": "7" * 64,
            "e.toml": "6" * 64,
        }
        assert list(result) == sorted(result)


# ===========================================================================
# 3. Java Floor, Loaders (Quilt/Forge/Paper Fill v3) & Version Selector
# ===========================================================================


def _mock_aresponse(status: int = 200, json_data: object = None) -> MagicMock:
    resp = MagicMock()
    resp.__aenter__.return_value = resp
    resp.status = status
    resp.json = AsyncMock(return_value=json_data)
    return resp


class TestJavaFloorAndLoaders:
    @pytest.fixture(autouse=True)
    def _clear_cache(self) -> None:
        clear_metadata_cache()

    @pytest.mark.asyncio
    async def test_quilt_metadata_loader_ref_and_url_resolution(self, tmp_path: Path) -> None:
        assert ServerType.display_name("quilt") == "Quilt"
        assert "quilt" in SOFTWARE_METADATA
        assert "quilt" in SERVER_TYPES_REQUIRING_MANUAL_INSTALL

        quilt_dir = tmp_path / "libraries" / "org" / "quiltmc" / "quilt-loader"
        (quilt_dir / "0.26.0").mkdir(parents=True)
        (quilt_dir / "0.25.0").mkdir(parents=True)
        assert derive_loader_ref_from_parts(
            ServerType.QUILT, "1.20.1", server_root=tmp_path
        ) == LoaderRef(id="quilt", version="0.25.0")
        assert derive_loader_ref_from_parts(ServerType.QUILT, "1.20.1") == LoaderRef(
            id="quilt", version="1.20.1"
        )

        with patch("aiohttp.ClientSession.get") as mock_get:
            mock_get.side_effect = [
                _mock_aresponse(
                    200,
                    [
                        {"version": "1.21.1", "stable": True},
                        {"version": "1.20.1", "stable": True},
                        {"version": "24w14potato", "stable": False},
                    ],
                ),
                _mock_aresponse(
                    200, [{"loader": {"version": "0.26.3"}}, {"loader": {"version": "0.25.0"}}]
                ),
                _mock_aresponse(200, [{"loader": {"version": "0.26.3"}}]),
            ]
            assert await fetch_quilt_versions() == ["1.21.1", "1.20.1"]
            assert await resolve_quilt_loader_version("1.20.1") == "0.26.3"
            assert (
                await _resolve_quilt_url("1.20.1")
                == "https://meta.quiltmc.org/v3/versions/loader/1.20.1/0.26.3/server/json"
            )

    @pytest.mark.asyncio
    async def test_forge_supported_range_and_create_server_rejection(self, tmp_path: Path) -> None:
        for mc in ("1.17.1", "1.18.2", "1.19.4", "1.20.1"):
            assert str(validate_forge_supported_version(mc)) == mc
        for bad_mc in ("1.16.5", "1.17.0", "1.20.2", "1.21.1", "26.1"):
            with pytest.raises(UnsupportedForgeVersionError) as exc_info:
                validate_forge_supported_version(bad_mc)
            assert exc_info.value.http_status == 422

        xml = """
        <metadata><versioning><versions>
          <version>1.21.1-52.0.30</version>
          <version>1.20.2-48.1.0</version>
          <version>1.20.1-47.4.23</version>
          <version>1.17.1-37.1.1</version>
          <version>1.17-36.0.0</version>
          <version>1.16.5-36.2.42</version>
        </versions></versioning></metadata>
        """
        with patch("aiohttp.ClientSession.get") as mock_get:
            resp = _mock_aresponse(200, xml)
            resp.text = AsyncMock(return_value=xml)
            mock_get.return_value = resp
            assert await fetch_forge_versions() == ["1.20.1", "1.17.1"]

        handler = CreateServerHandler(EventBus())
        for bad_mc in ("1.16.5", "1.20.2"):
            cmd = CreateServerCommand(
                name="forge-out-of-range",
                server_type="forge",
                minecraft_version=bad_mc,
                install_dir=str(tmp_path / f"srv-{bad_mc}"),
            )
            with pytest.raises(UnsupportedForgeVersionError) as exc_info:
                await handler.handle(cmd)
            assert exc_info.value.http_status == 422

    @pytest.mark.asyncio
    async def test_paper_fill_v3_stable_and_experimental_resolution(self) -> None:
        with patch("aiohttp.ClientSession.get") as mock_get:
            mock_get.side_effect = [
                _mock_aresponse(
                    200,
                    {"versions": {"26.1": ["26.1.1", "26.1.2"], "1.21": ["1.21.4", "1.21.1"]}},
                ),
                _mock_aresponse(
                    200,
                    [
                        {
                            "id": 10,
                            "channel": "STABLE",
                            "java": {"version": {"minimum": 25}},
                            "downloads": {
                                "server:default": {
                                    "url": "https://fill-data.papermc.io/v1/objects/10/paper-26.1.2-10.jar",
                                    "checksums": {"sha256": "1" * 64},
                                    "size": 1000,
                                }
                            },
                        },
                        {
                            "id": 25,
                            "channel": "STABLE",
                            "java": {"version": {"minimum": 25}},
                            "downloads": {
                                "server:default": {
                                    "url": "https://fill-data.papermc.io/v1/objects/25/paper-26.1.2-25.jar",
                                    "checksums": {"sha256": "2" * 64},
                                    "size": 2500,
                                }
                            },
                        },
                        {
                            "id": 99,
                            "channel": "BETA",
                            "downloads": {
                                "server:default": {
                                    "url": "https://fill-data.papermc.io/v1/objects/99/paper-26.1.2-99.jar"
                                }
                            },
                        },
                    ],
                ),
            ]
            res = await resolve_paper_build("26.1")
            assert res.mc_version == "26.1.2"
            assert res.build_id == 25
            assert res.channel == "STABLE"
            assert res.sha256 == "2" * 64
            assert res.size == 2500
            assert res.java_min_major == 25

        exp_builds = [
            {
                "id": 42,
                "channel": "BETA",
                "downloads": {
                    "server:default": {
                        "url": "https://fill-data.papermc.io/v1/objects/42/paper-1.21.5-42.jar"
                    }
                },
            },
            {
                "id": 45,
                "channel": "ALPHA",
                "downloads": {
                    "server:default": {
                        "url": "https://fill-data.papermc.io/v1/objects/45/paper-1.21.5-45.jar"
                    }
                },
            },
        ]
        with patch("aiohttp.ClientSession.get") as mock_get:
            mock_get.side_effect = [
                _mock_aresponse(200, {"versions": {"1.21": ["1.21.5"]}}),
                _mock_aresponse(200, exp_builds),
            ]
            with pytest.raises(VersionNotFoundError):
                await resolve_paper_build("1.21.5")

        with patch("aiohttp.ClientSession.get") as mock_get:
            mock_get.side_effect = [
                _mock_aresponse(200, {"versions": {"1.21": ["1.21.5"]}}),
                _mock_aresponse(200, exp_builds),
            ]
            res_exp = await resolve_paper_build("1.21.5", allow_experimental_paper_builds=True)
            assert res_exp.build_id == 45
            assert res_exp.channel == "ALPHA"

    @pytest.mark.parametrize(
        ("mc", "expected_major", "expected_tag", "expected_image"),
        [
            ("1.16.5", 8, 8, "eclipse-temurin:8-jre-jammy"),
            ("1.17.1", 16, 17, "eclipse-temurin:17-jre-jammy"),
            ("1.18", 17, 17, "eclipse-temurin:17-jre-jammy"),
            ("1.20.4", 17, 17, "eclipse-temurin:17-jre-jammy"),
            ("1.20.5", 21, 21, "eclipse-temurin:21-jre-jammy"),
            ("1.21.11", 21, 21, "eclipse-temurin:21-jre-jammy"),
            ("26.1", 25, 25, "eclipse-temurin:25-jre"),
            ("26.3", 25, 25, "eclipse-temurin:25-jre"),
            ("26.2.1", 25, 25, "eclipse-temurin:25-jre"),
        ],
    )
    def test_java_floor_contiguous_table_and_temurin_mapping(
        self, mc: str, expected_major: int, expected_tag: int, expected_image: str
    ) -> None:
        major = resolve_java_floor_from_mc_version(mc)
        assert major == expected_major
        assert map_java_major_to_temurin_tag(major) == expected_tag
        assert temurin_docker_image_for_java_major(major) == expected_image
        assert resolve_docker_image(minecraft_version=mc) == expected_image

    @pytest.mark.asyncio
    async def test_java_floor_metadata_remote_fetch_and_overrides(self) -> None:
        assert (
            await resolve_java_major(
                "1.21.4", mojang_version_json={"javaVersion": {"majorVersion": 21}}
            )
            == 21
        )
        assert (
            await resolve_java_major(
                "26.1",
                loader_id="paper",
                paper_version_json={"version": {"java": {"version": {"minimum": 25}}}},
            )
            == 25
        )
        assert await resolve_java_major("1.21.1", loader_id="fabric", fetch_remote=False) == 21

        manifest = json.dumps(
            {"versions": [{"id": "1.21.4", "url": "https://piston-meta.mojang.com/v1/1.21.4.json"}]}
        ).encode("utf-8")
        version_doc = json.dumps({"javaVersion": {"majorVersion": 21}}).encode("utf-8")
        with patch(
            "app.modules.versioning.infrastructure.java_floor.download_verified_bytes",
            new=AsyncMock(side_effect=[(manifest, None), (version_doc, None)]),
        ):
            assert await resolve_java_major("1.21.4", fetch_remote=True) == 21

        with patch(
            "app.modules.versioning.infrastructure.java_floor.download_verified_bytes",
            new=AsyncMock(
                return_value=(
                    json.dumps({"version": {"java": {"version": {"minimum": 25}}}}).encode("utf-8"),
                    None,
                )
            ),
        ):
            assert await resolve_java_major("26.1", loader_id="paper", fetch_remote=True) == 25

        with patch(
            "app.modules.versioning.infrastructure.java_floor.download_verified_bytes",
            new=AsyncMock(side_effect=RuntimeError("offline")),
        ):
            assert await resolve_java_major("1.20.5", loader_id="paper", fetch_remote=True) == 21

        assert (
            resolve_docker_image(
                config={"image": "custom/jre:21", "java_major": 8}, minecraft_version="26.1"
            )
            == "custom/jre:21"
        )
        assert (
            resolve_docker_image(config={"java_major": 25}, minecraft_version="1.20.4")
            == "eclipse-temurin:25-jre"
        )

    def test_version_selector_blocks_mc26_only_builds_for_mc121(self) -> None:
        mc26_only = PluginVersionInfo(
            version_id="v-26",
            project_id="letmedespawn",
            name="LetMeDespawn 1.26",
            version_number="1.26.10.3",
            game_versions=["26.1", "26.3"],
            loaders=["paper", "purpur"],
            files=[],
        )
        sel = select_best_version("purpur", "1.21.11", [mc26_only])
        assert sel.selected is None
        assert sel.notice_kind == "incompatible"


# ===========================================================================
# 4. LEC Store, LEC Builder (5 Loaders) & 7-Day Reference-Counted GC
# ===========================================================================


@_POSIX_ONLY
class TestLecStoreAndBuilder:
    @pytest.mark.asyncio
    async def test_build_quilt_lec_and_inherits_mismatch(self, tmp_path: Path) -> None:
        settings, layout = _make_layout(tmp_path)
        store = LecStore(layout, settings=settings)

        server_json = {
            "mainClass": QUILT_DEFAULT_MAIN_CLASS,
            "inheritsFrom": "1.20.1",
            "libraries": [
                {
                    "name": "org.quiltmc:quilt-loader:0.25.0",
                    "url": "https://maven.quiltmc.org/repository/release/",
                },
                {
                    "name": "net.fabricmc:intermediary:1.20.1",
                    "url": "https://maven.fabricmc.net/",
                },
            ],
        }
        responses: dict[str, bytes] = {
            "https://meta.quiltmc.org/v3/versions/loader/1.20.1/0.25.0/server/json": json.dumps(
                server_json
            ).encode("utf-8"),
            "https://maven.quiltmc.org/repository/release/"
            "libraries/org/quiltmc/quilt-loader/0.25.0/quilt-loader-0.25.0.jar": b"quilt-jar",
            "https://maven.fabricmc.net/"
            "libraries/net/fabricmc/intermediary/1.20.1/intermediary-1.20.1.jar": b"interm-jar",
            VANILLA_MANIFEST_URL: json.dumps(
                {
                    "versions": [
                        {
                            "id": "1.20.1",
                            "url": "https://piston-meta.mojang.com/v1/packages/1.20.1.json",
                        }
                    ]
                }
            ).encode("utf-8"),
            "https://piston-meta.mojang.com/v1/packages/1.20.1.json": json.dumps(
                {
                    "downloads": {
                        "server": {
                            "url": "https://piston-data.mojang.com/v1/objects/abc/server.jar",
                            "sha1": "a" * 40,
                            "size": 11,
                        }
                    }
                }
            ).encode("utf-8"),
            "https://piston-data.mojang.com/v1/objects/abc/server.jar": b"mojang-srv!",
        }

        async def fake_download(url: str, **_kwargs: object) -> tuple[bytes, None]:
            return responses[url], None

        builder = LecBuilder(layout, store=store, download_bytes=fake_download)
        res = await builder.ensure_lec("quilt/1.20.1/0.25.0")
        assert res.lec_key == "quilt/1.20.1/0.25.0"
        assert res.java_major == 17
        unix_rel = "libraries/org/quiltmc/quilt-loader/0.25.0/unix_args.txt"
        assert res.unix_args_relpath == unix_rel
        unix_text = (res.entry_dir / unix_rel).read_text(encoding="utf-8")
        assert (
            "-Dfabric.gameJarPath=libraries/net/minecraft/server/1.20.1/server-1.20.1.jar -cp "
            in unix_text
        )
        assert "libraries/org/quiltmc/quilt-loader/0.25.0/quilt-loader-0.25.0.jar:" in unix_text
        assert QUILT_DEFAULT_MAIN_CLASS in unix_text
        assert (
            res.entry_dir / "libraries/net/minecraft/server/1.20.1/server-1.20.1.jar"
        ).read_bytes() == b"mojang-srv!"
        assert store.is_ready("quilt/1.20.1/0.25.0")

        async def mismatch_download(_url: str, **_kwargs: object) -> tuple[bytes, None]:
            return json.dumps({"inheritsFrom": "1.19.4", "libraries": []}).encode("utf-8"), None

        bad_builder = LecBuilder(layout, store=store, download_bytes=mismatch_download)
        with pytest.raises(ValidationError, match="inheritsFrom"):
            await bad_builder.build_quilt_lec("1.20.1", "0.25.0")

    @pytest.mark.asyncio
    async def test_build_forge_neoforge_fabric_and_paper_lecs(self, tmp_path: Path) -> None:
        settings, layout = _make_layout(tmp_path)
        store = LecStore(layout, settings=settings)
        cas = ArtifactCas(layout.cas)

        async def fake_dl_bytes(_url: str, **_kwargs: object) -> tuple[bytes, None]:
            return b"PK\x03\x04installer", None

        # 1. Forge: forbidden root file purge & range bounds
        async def forge_runner(argv: list[str], cwd: str) -> int:
            assert argv == ["java", "-jar", "installer.jar", "--installServer"]
            root = Path(cwd)
            _write_file(
                root / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt",
                "-p libraries/forge.jar\n",
            )
            _write_file(
                root / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/forge.jar", b"jar"
            )
            for forbidden in FORBIDDEN_LEC_ROOT_FILES:
                _write_file(root / forbidden, "root-junk")
            return 0

        forge_builder = LecBuilder(
            layout, store=store, command_runner=forge_runner, download_bytes=fake_dl_bytes
        )
        with pytest.raises(UnsupportedForgeVersionError):
            await forge_builder.build_forge_lec("1.20.2", "48.0.0")
        with pytest.raises(UnsupportedForgeVersionError):
            await forge_builder.build_forge_lec("1.16.5", "36.2.42")
        forge_res = await forge_builder.ensure_lec("forge/1.20.1/47.4.23")
        assert forge_res.java_major == 17
        for forbidden in FORBIDDEN_LEC_ROOT_FILES:
            assert not (forge_res.entry_dir / forbidden).exists()
        assert (forge_res.entry_dir / EXPORT_MARKER_NAME).is_file()

        # 2. NeoForge modern + legacy 1.20.1
        async def neo_runner(_argv: list[str], cwd: str) -> int:
            root = Path(cwd)
            if (root / "installer.jar").exists():
                _write_file(
                    root / "libraries/net/neoforged/neoforge/21.1.92/unix_args.txt", "-cp neo.jar\n"
                )
                _write_file(
                    root / "libraries/net/minecraftforge/forge/1.20.1-47.1.106/unix_args.txt",
                    "-cp neo1201.jar\n",
                )
                _write_file(root / "run.sh", "#!/bin/sh\n")
            return 0

        neo_builder = LecBuilder(
            layout, store=store, command_runner=neo_runner, download_bytes=fake_dl_bytes
        )
        modern = await neo_builder.ensure_lec("neoforge/1.21.1/21.1.92")
        assert modern.java_major == 21
        assert modern.unix_args_relpath == "libraries/net/neoforged/neoforge/21.1.92/unix_args.txt"
        assert not (modern.entry_dir / "run.sh").exists()
        legacy = await neo_builder.ensure_lec("neoforge/1.20.1/1.20.1-47.1.106")
        assert legacy.java_major == 17
        assert (
            legacy.unix_args_relpath
            == "libraries/net/minecraftforge/forge/1.20.1-47.1.106/unix_args.txt"
        )

        # 3. Fabric: keeps libraries & .fabric/server only
        async def fabric_to_cas(_url: str, active_cas: ArtifactCas, **_kwargs: object) -> str:
            return active_cas.put_bytes(b"PK\x03\x04fabric-launcher")

        async def fabric_runner(_argv: list[str], cwd: str) -> int:
            root = Path(cwd)
            _write_file(root / "libraries/net/fabricmc/fabric-loader/0.16.10/loader.jar", b"lib")
            _write_file(root / "server.properties", "motd=x\n")
            return 0

        fabric_builder = LecBuilder(
            layout,
            store=store,
            cas=cas,
            command_runner=fabric_runner,
            download_to_cas=fabric_to_cas,
        )
        fab_res = await fabric_builder.ensure_lec("fabric/1.21.1/0.16.10/1.0.1")
        assert fab_res.java_major == 21
        assert (
            fab_res.entry_dir / "libraries/net/fabricmc/fabric-loader/0.16.10/loader.jar"
        ).is_file()
        assert (
            fab_res.entry_dir
            / ".fabric/server/fabric-server-mc.1.21.1-loader.0.16.10-launcher.1.0.1.jar"
        ).is_file()
        assert not (fab_res.entry_dir / "eula.txt").exists()
        assert not (fab_res.entry_dir / "server.properties").exists()
        assert not (
            fab_res.entry_dir / "fabric-server-mc.1.21.1-loader.0.16.10-launcher.1.0.1.jar"
        ).exists()

        # 4. Paper patchonly
        seen_argvs: list[list[str]] = []

        async def paper_to_cas(_url: str, active_cas: ArtifactCas, **_kwargs: object) -> str:
            return active_cas.put_bytes(b"PK\x03\x04paper-clip")

        async def paper_runner(argv: list[str], cwd: str) -> int:
            seen_argvs.append(argv)
            root = Path(cwd)
            _write_file(root / "cache/mojang_1.21.1.jar", b"mojang")
            _write_file(root / "versions/1.21.1/paper-1.21.1.jar", b"patched")
            _write_file(root / "libraries/com/google/guava/guava.jar", b"guava")
            return 0

        resolution = PaperBuildResolution(
            mc_version="1.21.1",
            build_id=133,
            channel="STABLE",
            download_url="https://fill-data.papermc.io/v1/objects/abc/paper-1.21.1-133.jar",
            sha256=None,
            size=None,
            java_min_major=21,
        )
        paper_builder = LecBuilder(
            layout, store=store, cas=cas, command_runner=paper_runner, download_to_cas=paper_to_cas
        )
        with patch(
            "app.modules.versioning.infrastructure.lec_builder.resolve_paper_build",
            return_value=resolution,
        ):
            paper_res = await paper_builder.ensure_lec("paper/1.21.1/133")
        assert seen_argvs == [
            ["java", "-Dpaperclip.patchonly=true", "-jar", "paper-1.21.1-133.jar"]
        ]
        assert paper_res.java_major == 21
        assert (paper_res.entry_dir / "cache/mojang_1.21.1.jar").is_file()
        assert (paper_res.entry_dir / "versions/1.21.1/paper-1.21.1.jar").is_file()
        assert (paper_res.entry_dir / "libraries/com/google/guava/guava.jar").is_file()
        assert not (paper_res.entry_dir / "paper-1.21.1-133.jar").exists()
        assert not (paper_res.entry_dir / "eula.txt").exists()

    @pytest.mark.asyncio
    async def test_invariants_attach_nlink_and_disk_headroom(self, tmp_path: Path) -> None:
        settings, layout = _make_layout(tmp_path)
        store = LecStore(layout, settings=settings)

        # Reject empty unix_args
        staging_empty = store.create_staging_dir("forge/1.20.1/47.4.23")
        _write_file(
            staging_empty / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt", b""
        )
        with pytest.raises(ValidationError, match="non-empty unix_args"):
            await store.publish_staged_entry(staging_empty, "forge/1.20.1/47.4.23", java_major=17)

        # Valid publish + tampering detection
        staging_ok = store.create_staging_dir("forge/1.20.1/47.4.23")
        _write_file(
            staging_ok / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt",
            "-cp libraries/forge.jar\n",
        )
        await store.publish_staged_entry(staging_ok, "forge/1.20.1/47.4.23", java_major=17)
        assert store.verify_entry("forge/1.20.1/47.4.23").file_count == 1
        _write_file(
            store.entry_dir("forge/1.20.1/47.4.23")
            / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt",
            "tampered",
        )
        with pytest.raises(ValidationError, match="manifest hash mismatch"):
            store.verify_entry("forge/1.20.1/47.4.23")

        # Hardlink inside staging rejected
        staging_hl = store.create_staging_dir("paper/1.21.1/133")
        src_file = tmp_path / "hardlink_src.jar"
        _write_file(src_file, b"jar")
        target_file = staging_hl / "libraries/org/example/x.jar"
        target_file.parent.mkdir(parents=True, exist_ok=True)
        os.link(src_file, target_file)
        with pytest.raises(ValidationError, match="hardlinked"):
            await store.publish_staged_entry(staging_hl, "paper/1.21.1/133", java_major=21)

        # Missing LEC -> 409, valid attach -> nlink == 1, low disk -> InsufficientStorageError
        with pytest.raises(LecMissingError) as exc_info:
            store.attach_to_target("paper/1.21.1/999", tmp_path / "dest-missing")
        assert exc_info.value.http_status == 409

        staging_p = store.create_staging_dir("paper/1.21.1/133")
        _write_file(staging_p / "cache/a.jar", b"abc")
        _write_file(staging_p / "libraries/b.jar", b"defg")
        await store.publish_staged_entry(staging_p, "paper/1.21.1/133", java_major=21)

        dest = tmp_path / "export-dest"
        assert store.attach_to_target("paper/1.21.1/133", dest) == 2
        assert (dest / "cache/a.jar").stat().st_nlink == 1
        assert (dest / "libraries/b.jar").stat().st_nlink == 1

        with (
            patch(
                "app.modules.versioning.infrastructure.lec_store.shutil.disk_usage",
                return_value=type("_Usage", (), {"free": 1})(),
            ),
            pytest.raises(InsufficientStorageError),
        ):
            store.attach_to_target("paper/1.21.1/133", tmp_path / "dest-full")

    @pytest.mark.asyncio
    async def test_gc_unused_caches_7_day_reference_counted_eviction(self, tmp_path: Path) -> None:
        settings, layout = _make_layout(tmp_path)
        store = LecStore(layout, settings=settings)
        cas = ArtifactCas(layout.cas)

        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        old_time = now - timedelta(days=8)
        recent_time = now - timedelta(days=3)

        d_host = cas.put_bytes(b"host-referenced-jar")
        d_git = cas.put_bytes(b"git-referenced-jar")
        d_recent = cas.put_bytes(b"recent-unreferenced-jar")
        d_stale = cas.put_bytes(b"stale-unreferenced-jar")

        for digest, ts in (
            (d_host, old_time),
            (d_git, old_time),
            (d_recent, recent_time),
            (d_stale, old_time),
        ):
            epoch = ts.timestamp()
            os.utime(cas.blob_path(digest), (epoch, epoch))

        async with database.session_factory() as session:
            for key, ts in (
                ("paper/1.21.1/100", old_time),
                ("fabric/1.21.1/0.16.10/1.0.1", old_time),
                ("quilt/1.20.1/0.25.0", recent_time),
                ("forge/1.20.1/47.4.23", old_time),
            ):
                st = store.create_staging_dir(key)
                if key.startswith("paper/"):
                    _write_file(st / "cache/paper.jar", b"p")
                elif key.startswith("fabric/"):
                    _write_file(st / "libraries/fabric.jar", b"f")
                    _write_file(st / ".fabric/server/launcher.jar", b"l")
                elif key.startswith("quilt/"):
                    _write_file(
                        st / "libraries/org/quiltmc/quilt-loader/0.25.0/unix_args.txt", "-cp a\n"
                    )
                else:
                    _write_file(
                        st / "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt",
                        "-cp b\n",
                    )
                await store.publish_staged_entry(
                    st, key, java_major=21, session=session, completed_at=ts
                )
            await session.commit()

        host_lock = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="paper", version="100"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="server.jar",
                    sha256=d_host,
                    size=len(b"host-referenced-jar"),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.PAPERMC,
                ),
            ),
            lec=LecRef(key="paper/1.21.1/100"),
        )
        _write_file(layout.server_meta / "srv-1" / "onx-jars.lock.json", dump_lockfile(host_lock))

        repo_dir = layout.repos / "srv-git"
        repo_dir.mkdir(parents=True)
        subprocess.run(["git", "init", "--initial-branch=main", str(repo_dir)], check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True
        )
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Tester"], check=True)
        git_lock = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.10"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/mod.jar",
                    sha256=d_git,
                    size=len(b"git-referenced-jar"),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
            lec=LecRef(key="fabric/1.21.1/0.16.10/1.0.1"),
        )
        _write_file(repo_dir / "onx-jars.lock.json", dump_lockfile(git_lock))
        subprocess.run(["git", "-C", str(repo_dir), "add", "onx-jars.lock.json"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "lock"], check=True)

        async with database.session_factory() as session:
            report = await store.gc_unused_caches(session=session, now=now)
            await session.commit()

            assert report.pruned_lec_keys == ("forge/1.20.1/47.4.23",)
            assert report.pruned_cas_digests == (d_stale,)
            assert report.freed_bytes > 0
            assert store.is_ready("paper/1.21.1/100")
            assert store.is_ready("fabric/1.21.1/0.16.10/1.0.1")
            assert store.is_ready("quilt/1.20.1/0.25.0")
            assert not store.entry_dir("forge/1.20.1/47.4.23").exists()
            assert cas.blob_path(d_host).is_file()
            assert cas.blob_path(d_git).is_file()
            assert cas.blob_path(d_recent).is_file()
            assert not cas.blob_path(d_stale).exists()
            assert await session.get(LoaderEnvCacheEntryModel, "forge/1.20.1/47.4.23") is None
            assert await session.get(LoaderEnvCacheEntryModel, "paper/1.21.1/100") is not None

    async def _seed_orphan_cache_scenario(self, tmp_path: Path) -> Any:
        settings = _make_settings(
            tmp_path, backup_storage_path=str(tmp_path / "backups")
        )
        layout = ensure_host_state_layout(settings)
        store = LecStore(layout, settings=settings)
        cas = ArtifactCas(layout.cas)
        now = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
        old_time = now - timedelta(days=8)

        digests = {
            "live": cas.put_bytes(b"live-jar"),
            "orphan": cas.put_bytes(b"orphan-jar"),
            "tier1": cas.put_bytes(b"tier1-jar"),
            "unused": cas.put_bytes(b"unused-jar"),
        }
        for digest in digests.values():
            epoch = old_time.timestamp()
            os.utime(cas.blob_path(digest), (epoch, epoch))

        keys = {
            "live": "paper/1.21.1/100",
            "orphan": "fabric/1.21.1/0.16.10/1.0.1",
            "unused": "forge/1.20.1/47.4.23",
        }
        payloads: dict[str, dict[str, bytes]] = {
            keys["live"]: {"cache/paper.jar": b"p"},
            keys["orphan"]: {"libraries/fabric.jar": b"f"},
            keys["unused"]: {
                "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt": b"-cp b\n"
            },
        }
        async with database.session_factory() as session:
            for key, files in payloads.items():
                staging = store.create_staging_dir(key)
                for relpath, data in files.items():
                    _write_file(staging / relpath, data)
                await store.publish_staged_entry(
                    staging, key, java_major=21, session=session, completed_at=old_time
                )
            await session.commit()

        def _lock(lec_key: str, loader_id: str, version: str, digest: str) -> bytes:
            return dump_lockfile(
                LockfileV21(
                    format=2,
                    mc="1.21.1",
                    loader=LoaderRef(id=loader_id, version=version),
                    base_overrides={},
                    files=(
                        LockfileFile(
                            path="mods/mod.jar",
                            sha256=digest,
                            size=4,
                            optional=False,
                            env_server=EnvServer.REQUIRED,
                            origin=Origin.MODRINTH,
                        ),
                    ),
                    lec=LecRef(key=lec_key),
                )
            )

        _write_file(
            layout.server_meta / "srv-live" / "onx-jars.lock.json",
            _lock(keys["live"], "paper", "100", digests["live"]),
        )
        _write_file(
            layout.server_meta / "srv-gone" / "onx-jars.lock.json",
            _lock(keys["orphan"], "fabric", "0.16.10", digests["orphan"]),
        )
        _write_file(layout.repos / "srv-live" / "marker.txt", b"live")
        for subdir in (
            layout.repos,
            layout.journal,
            layout.class_c_vault,
            layout.quarantine,
        ):
            _write_file(subdir / "srv-gone" / "marker.txt", b"orphan")

        tier1_dir = (
            Path(settings.backup_storage_path) / "tier1" / "srv-gone" / "backup-1"
        )
        _write_file(
            tier1_dir / ".onx-complete.json",
            json.dumps(
                {
                    "tier": "tier_1",
                    "backup_id": "backup-1",
                    "cas_digests": [digests["tier1"]],
                }
            ).encode("utf-8"),
        )

        return SimpleNamespace(
            settings=settings,
            layout=layout,
            store=store,
            cas=cas,
            digests=digests,
            keys=keys,
            now=now,
            tier1_dir=tier1_dir,
            live_servers=[("srv-live", "Live", None)],
        )

    @pytest.mark.asyncio
    async def test_classify_lec_references_and_orphan_single_delete(
        self, tmp_path: Path
    ) -> None:
        sc = await self._seed_orphan_cache_scenario(tmp_path)
        store = sc.store

        classification = store.classify_lec_references(
            sc.live_servers, settings=sc.settings, include_cas=True
        )
        live_info = classification.info_for(sc.keys["live"])
        assert live_info.status == "in_use"
        assert live_info.used_by == ({"server_id": "srv-live", "name": "Live"},)
        orphan_info = classification.info_for(sc.keys["orphan"])
        assert orphan_info.status == "orphaned"
        assert orphan_info.orphan_server_ids == ("srv-gone",)
        assert orphan_info.used_by == ()
        assert classification.info_for(sc.keys["unused"]).status == "unused"

        count, orphaned_bytes, orphan_ids = store.orphaned_host_state_summary(["srv-live"])
        assert count == 1
        assert orphan_ids == ("srv-gone",)
        assert orphaned_bytes > 0

        async with database.session_factory() as session:
            report = await store.gc_unused_caches(
                session=session,
                settings=sc.settings,
                now=sc.now,
                live_servers=sc.live_servers,
            )
            await session.commit()
            assert report.pruned_lec_keys == (sc.keys["unused"],)
            assert report.pruned_cas_digests == (sc.digests["unused"],)
            assert store.is_ready(sc.keys["orphan"])
            assert sc.cas.blob_path(sc.digests["orphan"]).is_file()
            assert sc.cas.blob_path(sc.digests["tier1"]).is_file()

            with pytest.raises(ConflictError):
                await store.gc_unused_caches(
                    session=session,
                    settings=sc.settings,
                    now=sc.now,
                    lec_key=sc.keys["live"],
                    live_servers=sc.live_servers,
                )

            deleted = await store.gc_unused_caches(
                session=session,
                settings=sc.settings,
                now=sc.now,
                lec_key=sc.keys["orphan"],
                live_servers=sc.live_servers,
            )
            await session.commit()
            assert deleted.pruned_lec_keys == (sc.keys["orphan"],)
            assert not store.entry_dir(sc.keys["orphan"]).exists()

            confirmed = await store.gc_unused_caches(
                session=session,
                settings=sc.settings,
                now=sc.now,
                lec_key=sc.keys["live"],
                confirm_in_use=True,
                live_servers=sc.live_servers,
            )
            await session.commit()
            assert confirmed.pruned_lec_keys == (sc.keys["live"],)

    @pytest.mark.asyncio
    async def test_purge_orphans_removes_host_state_and_dead_blobs(
        self, tmp_path: Path
    ) -> None:
        sc = await self._seed_orphan_cache_scenario(tmp_path)
        store = sc.store

        async with database.session_factory() as session:
            report = await store.gc_unused_caches(
                session=session,
                settings=sc.settings,
                now=sc.now,
                live_servers=sc.live_servers,
                purge_orphans=True,
            )
            await session.commit()

        assert report.pruned_orphan_server_ids == ("srv-gone",)
        layout = sc.layout
        for subdir in (
            layout.repos,
            layout.server_meta,
            layout.journal,
            layout.class_c_vault,
            layout.quarantine,
        ):
            assert not (subdir / "srv-gone").exists()
        assert (layout.server_meta / "srv-live" / "onx-jars.lock.json").is_file()
        assert (layout.repos / "srv-live" / "marker.txt").is_file()
        assert sc.tier1_dir.is_dir()
        assert store.is_ready(sc.keys["live"])
        assert not store.entry_dir(sc.keys["orphan"]).exists()
        assert not store.entry_dir(sc.keys["unused"]).exists()
        assert sc.cas.blob_path(sc.digests["live"]).is_file()
        assert sc.cas.blob_path(sc.digests["tier1"]).is_file()
        assert not sc.cas.blob_path(sc.digests["orphan"]).exists()
        assert not sc.cas.blob_path(sc.digests["unused"]).exists()


# ===========================================================================
# 5. NBT Reader, MC SLP, 5-Check Test Boot v2 & Terminal Sync
# ===========================================================================


class _FakeRcon:
    def __init__(self, response: str = "Saved the game", *, fail: bool = False) -> None:
        self.response = response
        self.fail = fail
        self.commands: list[str] = []
        self.closed = False

    async def send_command(self, cmd: str) -> str:
        self.commands.append(cmd)
        if self.fail:
            raise RuntimeError("RCON socket error")
        return self.response

    async def close(self) -> None:
        self.closed = True


class TestNbtSlpAndHealthGate:
    def test_nbt_reader_parses_all_tag_types_and_rejects_corrupt(self, tmp_path: Path) -> None:
        gz_bytes = _build_full_level_dat_bytes(data_version=3955, version_id="1.21.1")
        parsed = parse_nbt_bytes(gz_bytes)
        data = parsed["Data"]
        assert data["DataVersion"] == 3955
        assert data["LevelName"] == "world"
        assert data["byteVal"] == -5
        assert data["shortVal"] == 1234
        assert data["longVal"] == 9_999_999_999
        assert data["floatVal"] == pytest.approx(1.5)
        assert data["doubleVal"] == pytest.approx(3.25)
        assert data["bytesVal"] == b"\x01\x02\x03"
        assert data["listVal"] == ["a", "b"]
        assert data["intsVal"] == [10, -20]
        assert data["longsVal"] == [100, -200]

        level_dat = tmp_path / "level.dat"
        level_dat.write_bytes(gz_bytes)
        info = read_level_dat_version(level_dat)
        assert info.data_version == 3955
        assert info.version_id == "1.21.1"
        assert info.version_name == "1.21.1"
        assert info.level_name == "world"

        assert known_data_version_for_mc("1.21.1") == 3955
        assert known_data_version_for_mc("1.21.11") == 4671
        assert known_data_version_for_mc("26.1") == 4700
        assert known_data_version_for_mc("99.99") is None

        assert (
            verify_level_dat_target(
                level_dat, expected_min_data_version=3955, target_mc="1.21.1"
            ).data_version
            == 3955
        )
        with pytest.raises(NbtParseError):
            verify_level_dat_target(level_dat, expected_min_data_version=4500, target_mc="26.1")

        for bad_payload in (
            b"",
            gz_bytes[:-5],
            gzip.compress(struct.pack(">B", TAG_INT) + _nbt_str("x") + struct.pack(">i", 1)),
            b"\x0a" * (MAX_NBT_UNCOMPRESSED_BYTES + 1),
            gzip.compress(b"\x00" * (MAX_NBT_UNCOMPRESSED_BYTES + 64)),
        ):
            with pytest.raises(NbtParseError):
                parse_nbt_bytes(bad_payload)

    def test_cross_loader_readiness_regex_and_ansi_stripping(self) -> None:
        lines = [
            '[12:34:56 INFO]: Done (3.456s)! For help, type "help"',
            "[12:34:56] [Server thread/INFO]: Done (1,234s)! For help, type 'help'",
            (
                '[12:34:56] [ServerMain/INFO] [minecraft/DedicatedServer]: '
                'Done (12.3s)! For help, type "help"'
            ),
            (
                '[12:34:56] [Server thread/INFO] [minecraft/DedicatedServer]: '
                'Done (8.1s)! For help, type "help"'
            ),
        ]
        for line in lines:
            assert matches_boot_done_regex(line) is True

        for bad in (
            "Done (1.0s)!",
            '[12:34:56 WARN]: Done (1.0s)! For help, type "help"',
            "[12:34:56 INFO]: Preparing spawn area: 99%",
        ):
            assert matches_boot_done_regex(bad) is False

        ansi_line = '\x1b[32m[12:34:56 INFO]\x1b[0m: Done (14.221s)! For help, type "help"'
        assert strip_ansi_codes(ansi_line).startswith("[12:34:56 INFO]: Done")
        assert matches_boot_done_regex([ansi_line]) is True

    @pytest.mark.asyncio
    async def test_poll_boot_signals_strict_stdout_only_ignores_latest_log(
        self, tmp_path: Path
    ) -> None:
        latest_log = tmp_path / "logs" / "latest.log"
        latest_log.parent.mkdir(parents=True)
        latest_log.write_text(
            '[12:34:56 INFO]: Done (1.0s)! For help, type "help"\n', encoding="utf-8"
        )
        started_at = datetime.now(UTC)
        stdout_ticks = 0

        async def get_stdout_since(since: datetime) -> list[str]:
            nonlocal stdout_ticks
            assert since == started_at
            stdout_ticks += 1
            return ["[12:34:57 INFO]: Still loading..."]

        res = await poll_boot_signals(
            timeout=0.05,
            poll_interval=0.01,
            log_path=latest_log,
            log_since=started_at,
            get_logs_since=get_stdout_since,
            use_strict_done_regex=True,
            strict_stdout_only=True,
        )
        assert res.passed is False
        assert stdout_ticks >= 1

    @pytest.mark.asyncio
    async def test_mc_slp_status_and_ping_pong_roundtrip(self) -> None:
        status_payload = {
            "version": {"name": "Purpur 1.21.11", "protocol": 770},
            "players": {"max": 20, "online": 3},
            "description": {"text": "Welcome ", "extra": [{"text": "Home"}]},
        }

        async def _handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                assert await _read_varint(reader) > 0
                assert await _read_varint(reader) == 0x00
                await _read_varint(reader)  # protocol
                host_len = await _read_varint(reader)
                await reader.readexactly(host_len + 2)
                assert await _read_varint(reader) == 1

                assert await _read_varint(reader) == 1
                assert await _read_varint(reader) == 0x00

                encoded = json.dumps(status_payload).encode("utf-8")
                writer.write(_pack_packet(0x00, _encode_varint(len(encoded)) + encoded))
                await writer.drain()

                assert await _read_varint(reader) == 9
                assert await _read_varint(reader) == 0x01
                token_bytes = await reader.readexactly(8)
                writer.write(_pack_packet(0x01, token_bytes))
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        server = await asyncio.start_server(_handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            res = await probe_minecraft_slp("127.0.0.1", port, timeout_seconds=3.0)

        assert res.reachable is True
        assert res.version_name == "Purpur 1.21.11"
        assert res.protocol_version == 770
        assert res.players_online == 3
        assert res.players_max == 20
        assert res.motd == "Welcome Home"
        assert res.latency_ms is not None and res.latency_ms >= 0
        assert res.error is None

    @pytest.mark.asyncio
    async def test_mc_slp_bounded_timeout_on_hanging_socket(self) -> None:
        async def _hang_client(
            _reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            try:
                await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                pass
            finally:
                writer.close()

        server = await asyncio.start_server(_hang_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        t0 = time.monotonic()
        res = await probe_minecraft_slp("127.0.0.1", port, timeout_seconds=0.1)
        elapsed = time.monotonic() - t0
        server.close()

        assert res.reachable is False
        assert res.error is not None and "timed out" in res.error
        assert elapsed < 1.0

    def test_slp_version_matches_mc_rejects_minor_prefix_false_positive(self) -> None:
        assert slp_version_matches_mc("Paper 1.21.4", "1.21.4") is True
        assert slp_version_matches_mc("Purpur 1.21.11", "1.21.11") is True
        assert slp_version_matches_mc("Paper 1.21.11-R0.1", "1.21.11") is True
        assert slp_version_matches_mc("1.21.11", "1.21.11") is True
        assert slp_version_matches_mc("26.3", "26.3") is True
        assert slp_version_matches_mc("Paper 1.21.4", "1.21") is False
        assert slp_version_matches_mc("Paper 1.21.1", "1.21.11") is False
        assert slp_version_matches_mc("Purpur 1.21.4", "1.21.11") is False
        assert slp_version_matches_mc("Purpur 1.21.1", "1.21.11") is False
        assert slp_version_matches_mc(None, "1.21.11") is False

    @pytest.mark.asyncio
    async def test_upgrade_health_gate_4_steps_mtime_retry_and_failures(
        self, tmp_path: Path
    ) -> None:
        with pytest.raises(ValidationError):
            validate_health_gate_timeout(29)
        with pytest.raises(ValidationError):
            validate_health_gate_timeout(1801)
        assert validate_health_gate_timeout(299) == 299
        assert validate_health_gate_timeout(901) == 901
        with pytest.raises(ValidationError):
            validate_health_gate_timeout(True)  # type: ignore[arg-type]
        assert validate_health_gate_timeout(300) == 300
        assert validate_health_gate_timeout(900) == 900

        server_root = tmp_path / "srv"
        world_dir = server_root / "world"
        world_dir.mkdir(parents=True)
        (world_dir / "dimensions" / "minecraft" / "the_nether").mkdir(parents=True)
        (world_dir / "dimensions" / "minecraft" / "the_end").mkdir(parents=True)

        started_at = datetime.now(UTC)
        level_dat = world_dir / "level.dat"
        level_dat.write_bytes(_build_full_level_dat_bytes(data_version=3700, version_id="1.20.4"))
        old_ts = (started_at - timedelta(minutes=5)).timestamp()
        os.utime(level_dat, (old_ts, old_ts))

        rcon = _FakeRcon()
        sleep_calls = 0

        async def fake_sleep(_sec: float) -> None:
            nonlocal sleep_calls
            sleep_calls += 1
            if sleep_calls == 2:
                level_dat.write_bytes(
                    _build_full_level_dat_bytes(data_version=3955, version_id="1.21.1")
                )
                new_ts = (started_at + timedelta(seconds=1)).timestamp()
                os.utime(level_dat, (new_ts, new_ts))

        async def stdout_ok(_since: datetime) -> list[str]:
            return ['[12:34:56 INFO]: Done (2.5s)! For help, type "help"']

        async def alive() -> bool:
            return True

        async def tcp_ok() -> bool:
            return True

        evaluator = UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.1",
            get_stdout_since=stdout_ok,
            liveness_check=alive,
            tcp_probe=tcp_ok,
            rcon_client=rcon,
            dimension_smoke_check=check_dimension_smoke_paths,
            boot_timeout_seconds=5,
            poll_interval_seconds=0.01,
            mtime_poll_interval_seconds=0.01,
            mtime_max_wait_seconds=1.0,
            sleep=fake_sleep,
            _allow_test_timeout=True,
        )
        res = await evaluator.evaluate()
        assert res.passed is True
        assert res.data_version == 3955
        assert res.version_id == "1.21.1"
        assert rcon.commands == ["save-all flush"]
        assert rcon.closed is True
        assert sleep_calls >= 2

        # Step 2 failure (RCON error still closes client in finally)
        bad_rcon = _FakeRcon(fail=True)
        res_s2 = await UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.1",
            get_stdout_since=stdout_ok,
            liveness_check=alive,
            tcp_probe=tcp_ok,
            rcon_client=bad_rcon,
            boot_timeout_seconds=2,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_s2.passed is False
        assert res_s2.failed_step == STEP_2_TCP_RCON_FLUSH
        assert bad_rcon.closed is True

        # Step 3 failure (stale DataVersion even though mtime is fresh)
        level_dat.write_bytes(_build_full_level_dat_bytes(data_version=3700, version_id="1.20.4"))
        new_ts = (started_at + timedelta(seconds=2)).timestamp()
        os.utime(level_dat, (new_ts, new_ts))
        res_s3 = await UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.1",
            get_stdout_since=stdout_ok,
            liveness_check=alive,
            tcp_probe=tcp_ok,
            rcon_client=_FakeRcon(),
            boot_timeout_seconds=2,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_s3.passed is False
        assert res_s3.failed_step == STEP_3_NBT_DATA_VERSION

        # Step 4 failure (dimension smoke check returns False)
        level_dat.write_bytes(_build_full_level_dat_bytes(data_version=3955, version_id="1.21.1"))
        os.utime(level_dat, (new_ts, new_ts))
        res_s4 = await UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.1",
            get_stdout_since=stdout_ok,
            liveness_check=alive,
            tcp_probe=tcp_ok,
            rcon_client=_FakeRcon(),
            dimension_smoke_check=lambda _p: False,
            boot_timeout_seconds=2,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_s4.passed is False
        assert res_s4.failed_step == STEP_4_DIMENSION_SMOKE

        # Overarching hard timeout at Step 1 aborts hanging probe
        async def never_done(_since: datetime) -> list[str]:
            await asyncio.sleep(1.0)
            return []

        res_to = await UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.1",
            get_stdout_since=never_done,
            liveness_check=alive,
            boot_timeout_seconds=0.05,  # type: ignore[arg-type]
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_to.passed is False
        assert res_to.failed_step == STEP_1_STDOUT_DONE
        assert "timed out" in (res_to.reason or "").lower()

        # RCON disabled does not falsely fail Step 2 on stale level.dat mtime
        level_dat.write_bytes(_build_full_level_dat_bytes(data_version=4671, version_id="1.21.11"))
        os.utime(level_dat, (old_ts, old_ts))
        res_no_rcon = await UpgradeHealthGateEvaluator(
            container_started_at=started_at,
            server_root=server_root,
            target_mc="1.21.11",
            get_stdout_since=stdout_ok,
            liveness_check=alive,
            tcp_probe=tcp_ok,
            rcon_client=None,
            boot_timeout_seconds=2,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_no_rcon.passed is True
        assert res_no_rcon.data_version == 4671

    @pytest.mark.asyncio
    async def test_health_gate_v2_lazy_refresh_slp_rcon_and_external_check5(
        self, tmp_path: Path
    ) -> None:
        # 1. Lazy refresh + no false rollback when RCON disabled & autosave pending
        _write_level_dat(tmp_path, data_version=4189, version_name="1.21.4")
        stale_started_at = datetime.now(UTC) - timedelta(minutes=5)
        seen_since: list[datetime] = []
        recorded_progress: list[tuple[list[dict[str, Any]], float]] = []

        async def _stdout_since(since: datetime) -> list[str]:
            seen_since.append(since)
            return ['\x1b[36m[12:00:01 INFO]\x1b[0m: Done (9.420s)! For help, type "help"']

        async def _refresh_state() -> dict[str, Any]:
            return {
                "container_started_at": datetime.now(UTC) - timedelta(seconds=1),
                "rcon_client": None,
            }

        async def _fake_slp(_host: str, _port: int, **_kw: Any) -> SlpProbeResult:
            return SlpProbeResult(reachable=True, latency_ms=4, version_name="Purpur 1.21.11")

        res = await UpgradeHealthGateEvaluator(
            container_started_at=stale_started_at,
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=_stdout_since,
            liveness_check=AsyncMock(return_value=True),
            slp_probe=_fake_slp,
            rcon_client=MagicMock(),
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            mtime_max_wait_seconds=0.05,
            refresh_state=_refresh_state,
            on_check=lambda checks, prog: recorded_progress.append((checks, prog)),
            _allow_test_timeout=True,
        ).evaluate()
        assert res.passed is True
        assert seen_since and seen_since[0] > stale_started_at + timedelta(minutes=4)
        check_map = {c["id"]: c for c in res.checks}
        assert check_map[CHECK_STARTUP_LOG]["status"] == "passed"
        assert check_map[CHECK_LOCAL_SLP]["status"] == "passed"
        assert "Purpur 1.21.11" in (check_map[CHECK_LOCAL_SLP]["detail"] or "")
        assert check_map[CHECK_RCON_FLUSH]["status"] == "skipped"
        assert check_map[CHECK_WORLD_NBT]["status"] == "passed"
        assert "autosave pending" in (check_map[CHECK_WORLD_NBT]["detail"] or "")
        assert check_map[CHECK_NETWORK_REACHABILITY]["status"] == "skipped"
        assert recorded_progress[-1][1] == 1.0

        # 2. Stale SLP version & corrupt level.dat rejected
        async def _stale_slp(_host: str, _port: int, **_kw: Any) -> SlpProbeResult:
            return SlpProbeResult(reachable=True, latency_ms=5, version_name="Purpur 1.21.4")

        res_stale = await UpgradeHealthGateEvaluator(
            container_started_at=datetime.now(UTC) - timedelta(seconds=1),
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=AsyncMock(
                return_value=['[12:00:01 INFO]: Done (4.0s)! For help, type "help"']
            ),
            liveness_check=AsyncMock(return_value=True),
            slp_probe=_stale_slp,
            rcon_client=None,
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            mtime_max_wait_seconds=0.05,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_stale.passed is False
        assert res_stale.failed_step == STEP_2_TCP_RCON_FLUSH

        (tmp_path / "world" / "level.dat").write_bytes(b"not-valid-nbt")
        res_corrupt = await UpgradeHealthGateEvaluator(
            container_started_at=datetime.now(UTC) - timedelta(seconds=1),
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=AsyncMock(
                return_value=['[12:00:01 INFO]: Done (4.0s)! For help, type "help"']
            ),
            liveness_check=AsyncMock(return_value=True),
            slp_probe=AsyncMock(
                return_value=SlpProbeResult(
                    reachable=True, latency_ms=3, version_name="Purpur 1.21.11"
                )
            ),
            rcon_client=None,
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            mtime_max_wait_seconds=0.05,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_corrupt.passed is False
        assert res_corrupt.failed_step == STEP_3_NBT_DATA_VERSION

        # 3. RCON auto-connect & flush
        lvl = _write_level_dat(tmp_path, data_version=4671, version_name="1.21.11")
        started = datetime.now(UTC) - timedelta(seconds=2)
        os.utime(lvl, (time.time(), time.time()))
        calls: list[str] = []

        class _AutoConnectRcon:
            def __init__(self) -> None:
                self.connected = False

            async def connect(self) -> None:
                self.connected = True
                calls.append("connect")

            async def send_command(self, cmd: str) -> str:
                if not self.connected:
                    await self.connect()
                calls.append(f"cmd:{cmd}")
                return "Saved the game"

            async def close(self) -> None:
                calls.append("close")

        res_rcon = await UpgradeHealthGateEvaluator(
            container_started_at=started,
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=AsyncMock(
                return_value=['[12:00:01 INFO]: Done (4.0s)! For help, type "help"']
            ),
            liveness_check=AsyncMock(return_value=True),
            slp_probe=AsyncMock(
                return_value=SlpProbeResult(
                    reachable=True, latency_ms=2, version_name="Purpur 1.21.11"
                )
            ),
            rcon_client=_AutoConnectRcon(),
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_rcon.passed is True
        assert calls == ["connect", "cmd:save-all flush", "close"]
        assert {c["id"]: c["status"] for c in res_rcon.checks}[CHECK_RCON_FLUSH] == "passed"

        # 4. Check 5 external SLP pass & non-destructive warn
        res_pass = await UpgradeHealthGateEvaluator(
            container_started_at=datetime.now(UTC) - timedelta(seconds=1),
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=AsyncMock(
                return_value=['[12:00:01 INFO]: Done (3.0s)! For help, type "help"']
            ),
            liveness_check=AsyncMock(return_value=True),
            slp_probe=AsyncMock(
                return_value=SlpProbeResult(
                    reachable=True, latency_ms=3, version_name="Purpur 1.21.11"
                )
            ),
            external_target=("demo.joinmc.link", 25565, "playit"),
            verify_public_network=True,
            external_slp_probe=AsyncMock(
                return_value=SlpProbeResult(
                    reachable=True, latency_ms=64, version_name="Purpur 1.21.11"
                )
            ),
            external_backoff_seconds=0.01,
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_pass.passed is True
        assert res_pass.warnings == ()
        chk5 = {c["id"]: c for c in res_pass.checks}[CHECK_NETWORK_REACHABILITY]
        assert chk5["status"] == "passed"
        assert "playit" in (chk5["detail"] or "")
        assert "64ms" in (chk5["detail"] or "")

        res_warn = await UpgradeHealthGateEvaluator(
            container_started_at=datetime.now(UTC) - timedelta(seconds=1),
            server_root=tmp_path,
            target_mc="1.21.11",
            get_stdout_since=AsyncMock(
                return_value=['[12:00:01 INFO]: Done (3.0s)! For help, type "help"']
            ),
            liveness_check=AsyncMock(return_value=True),
            slp_probe=AsyncMock(
                return_value=SlpProbeResult(
                    reachable=True, latency_ms=3, version_name="Purpur 1.21.11"
                )
            ),
            external_target=("demo.joinmc.link", 25565, "playit"),
            verify_public_network=True,
            external_slp_probe=AsyncMock(
                return_value=SlpProbeResult(reachable=False, error="timed out")
            ),
            external_backoff_seconds=0.01,
            boot_timeout_seconds=10,
            poll_interval_seconds=0.01,
            _allow_test_timeout=True,
        ).evaluate()
        assert res_warn.passed is True
        assert len(res_warn.warnings) == 1
        assert "demo.joinmc.link:25565" in res_warn.warnings[0]
        assert {c["id"]: c for c in res_warn.checks}[CHECK_NETWORK_REACHABILITY][
            "status"
        ] == "warned"

    def test_operation_fail_and_timeout_close_in_progress_steps_and_freeze_elapsed(self) -> None:
        op = Operation.create(type="SERVER_UPGRADE", target_type="server", target_id="srv-1")
        op.add_step("PREPARE_AND_DOWNLOAD", sequence=1)
        op.add_step("HEALTH_GATE", sequence=2)
        t0 = datetime.now(UTC) - timedelta(seconds=120)
        op.prepare()
        op.start(at=t0)
        op.start_step("PREPARE_AND_DOWNLOAD", at=t0)
        op.complete_step("PREPARE_AND_DOWNLOAD", at=t0 + timedelta(seconds=10))
        op.start_step("HEALTH_GATE", at=t0 + timedelta(seconds=10))

        finish_at = t0 + timedelta(seconds=45)
        op.fail("UPGRADE_ROLLED_BACK", "Boot failed", failed_step_id="HEALTH_GATE", at=finish_at)
        hg = op.get_step("HEALTH_GATE")
        assert hg is not None
        assert hg.status == StepStatus.FAILED
        assert hg.completed_at == finish_at
        assert hg.elapsed_ms == 35_000

        # Legacy IN_PROGRESS row on terminal op still freezes elapsed_ms
        hg.status = StepStatus.IN_PROGRESS
        hg.completed_at = None
        hg.elapsed_ms = 0
        resp = OperationDetailResponse.from_domain(op)
        hg_resp = next(s for s in resp.steps if s.step_id == "HEALTH_GATE")
        assert hg_resp.elapsed_ms == 35_000
        assert (
            OperationStepResponse.from_domain(
                hg, parent_terminal=True, parent_finished_at=finish_at
            ).elapsed_ms
            == 35_000
        )

        # time_out() closes IN_PROGRESS steps
        op2 = Operation.create(type="SERVER_UPGRADE", target_type="server", target_id="srv-1")
        op2.add_step("HEALTH_GATE", sequence=1)
        op2.prepare()
        op2.start(at=t0)
        op2.start_step("HEALTH_GATE", at=t0)
        op2.time_out(at=finish_at)
        hg2 = op2.get_step("HEALTH_GATE")
        assert hg2 is not None
        assert hg2.status == StepStatus.FAILED
        assert hg2.completed_at == finish_at

    @pytest.mark.asyncio
    async def test_startup_reconciler_closes_stranded_steps_and_applying_upgrades(self) -> None:
        await seed_server("srv-5a206ead", "Stranded", None)
        started = datetime.now(UTC) - timedelta(minutes=10)
        finished = started + timedelta(seconds=300)

        async with database.session_factory() as session:
            session.add_all(
                [
                    OperationModel(
                        id="op-stranded-1",
                        type="SERVER_UPGRADE",
                        target_type="server",
                        target_id="srv-5a206ead",
                        status=OperationStatus.FAILED.value,
                        current_step_id="HEALTH_GATE",
                        failure_code="PROCESS_TERMINATED",
                        error_message="Backend restarted",
                        created_at=started,
                        started_at=started,
                        finished_at=finished,
                    ),
                    OperationStepModel(
                        id="step-stranded-hg",
                        operation_id="op-stranded-1",
                        step_id="HEALTH_GATE",
                        sequence=4,
                        status=StepStatus.IN_PROGRESS.value,
                        elapsed_ms=0,
                        started_at=started + timedelta(seconds=60),
                        completed_at=None,
                    ),
                    ServerUpgradeModel(
                        id="upg-stranded-1",
                        server_id="srv-5a206ead",
                        kind="server_upgrade",
                        mode="simple",
                        status="applying",
                        source_mc="1.21.4",
                        target_mc="1.21.11",
                        target_loader_id="purpur",
                        target_loader_version="latest",
                        operation_id="op-stranded-1",
                        pinned_until_confirm=False,
                        health_gate_passed=False,
                        created_at=started,
                        updated_at=started,
                    ),
                ]
            )
            await session.commit()

        await OperationRecoveryReconciler(event_bus=None).reconcile_on_startup()

        async with database.session_factory() as session:
            healed_step = (
                await session.execute(
                    select(OperationStepModel).where(OperationStepModel.id == "step-stranded-hg")
                )
            ).scalar_one()
            healed_upg = await session.get(ServerUpgradeModel, "upg-stranded-1")

        assert healed_step.status == StepStatus.FAILED.value
        assert healed_step.completed_at is not None
        assert healed_step.elapsed_ms == 240_000
        assert healed_upg is not None
        assert healed_upg.status == "failed"
        assert healed_upg.error_code == "PROCESS_TERMINATED"

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_ensure_cas_and_lec_emits_structured_artifact_progress(
        self, tmp_path: Path
    ) -> None:
        _, layout = _make_layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        cached_digest = cas.put_bytes(b"cached-plugin-bytes")

        async def _fake_download(
            url: str, target_cas: ArtifactCas, *, on_progress: Any = None, **_kw: Any
        ) -> VerifiedDownloadResult:
            if on_progress is not None:
                await on_progress(500, 1000)
            digest = target_cas.put_bytes(b"downloaded-plugin-bytes")
            return VerifiedDownloadResult(
                sha256=digest,
                sha512="0" * 128,
                sha1="0" * 40,
                size=23,
                final_url=url,
                redirect_count=0,
            )

        svc = ModpackUpgradeService(
            layout, session_factory=MagicMock(), cas=cas, download_to_cas=_fake_download
        )
        current_lf = LockfileV21(
            format=2,
            mc="1.21.4",
            loader=LoaderRef(id="purpur", version="latest"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="plugins/Cached.jar",
                    sha256=cached_digest,
                    size=19,
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),
            ),
        )
        matrix = CompatibilityMatrix(
            source_mc="1.21.4",
            target_mc="1.21.11",
            source_loader=LoaderRef(id="purpur", version="latest"),
            target_loader=LoaderRef(id="purpur", version="latest"),
            entries=(
                MatrixEntry(
                    path="plugins/Cached.jar",
                    status=MatrixStatus.UNCHANGED,
                    origin="modrinth",
                    source_sha256=cached_digest,
                ),
                MatrixEntry(
                    path="plugins/Updated.jar",
                    status=MatrixStatus.CARRIED,
                    origin="modrinth",
                    download_url="https://cdn.modrinth.com/data/abc/Updated-2.jar",
                    target_filename="Updated-2.jar",
                    target_size=1000,
                ),
            ),
        )
        snapshots: list[tuple[float, dict[str, Any]]] = []

        async def _on_progress(prog: float, ctx: dict[str, Any]) -> None:
            snapshots.append((prog, ctx))

        await svc._ensure_cas_and_lec(
            matrix,
            current_lockfile=current_lf,
            target_lec_key=None,
            extra_allowed_hosts=(),
            target_mc="1.21.11",
            target_loader=LoaderRef(id="purpur", version="latest"),
            on_progress=_on_progress,
        )
        assert len(snapshots) >= 3
        final_artifacts = {a["name"]: a for a in snapshots[-1][1]["artifacts"]}
        assert final_artifacts["Cached.jar"]["status"] == "cached"
        assert final_artifacts["Updated-2.jar"]["status"] == "ready"
        assert final_artifacts["Purpur 1.21.11"]["status"] == "ready"

    def test_btrfs_driver_copy_fallback_succeeds_when_reflink_unsupported(
        self, tmp_path: Path
    ) -> None:
        src = tmp_path / "srv"
        (src / "world").mkdir(parents=True)
        (src / "world" / "level.dat").write_bytes(b"hello-world")
        dst = tmp_path / "snap"

        fake_proc = MagicMock(returncode=1, stderr="cp: failed to clone: Operation not supported")
        with patch("subprocess.run", return_value=fake_proc):
            size = BtrfsZfsSnapshotDriver.create_snapshot(src, dst, allow_copy_fallback=True)
        assert size == len(b"hello-world")
        assert (dst / "world" / "level.dat").read_bytes() == b"hello-world"


# ===========================================================================
# 6. Compatibility Matrix, BFS & 3-Way Config Merge
# ===========================================================================


@_POSIX_ONLY
class TestUpgradeMatrixAndMerge:
    @pytest.mark.asyncio
    async def test_hash_only_lookup_client_only_filter_and_unresolved_carried(
        self, tmp_path: Path
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        mod_a = b"mod-a-bytes"
        sha256_a, sha512_a, _ = _hashes(mod_a)
        cas.put_bytes(mod_a)

        mod_client = b"mod-client-bytes"
        sha256_c, sha512_c, _ = _hashes(mod_client)
        cas.put_bytes(mod_client)

        custom_jar = b"spigot-custom-plugin"
        sha256_u, sha512_u, _ = _hashes(custom_jar)
        cas.put_bytes(custom_jar)

        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.15.11"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/a.jar",
                    sha256=sha256_a,
                    sha512=None,  # Computed from CAS
                    size=len(mod_a),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                ),
                LockfileFile(
                    path="mods/clientish.jar",
                    sha256=sha256_c,
                    sha512=sha512_c,
                    size=len(mod_client),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    project_id="proj-c",
                    version_id="ver-c-old",
                ),
                LockfileFile(
                    path="plugins/custom-spigot.jar",
                    sha256=sha256_u,
                    sha512=sha512_u,
                    size=len(custom_jar),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                ),
            ),
        )
        client = _FakeModrinth(
            version_files={
                sha512_a: _ver("ver-a-1", "proj-a", game_versions=("1.20.4",)),
                sha512_c: _ver("ver-c-1", "proj-c", game_versions=("1.20.4",)),
            },
            updates={
                sha512_a: _ver(
                    "ver-a-2",
                    "proj-a",
                    filename="a-new.jar",
                    environment="server_only",
                    deps=(
                        ModrinthDependency(
                            version_id=None,
                            project_id="opt-proj",
                            file_name=None,
                            dependency_type="optional",
                        ),
                    ),
                ),
                sha512_c: _ver("ver-c-2", "proj-c", environment="client_only"),
            },
        )
        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert len(client.lookup_files_calls) == 1
        assert set(client.lookup_files_calls[0]) == {sha512_a, sha512_c, sha512_u}

        by_path = {e.path: e for e in matrix.entries}
        assert by_path["mods/a.jar"].status == MatrixStatus.CARRIED
        assert by_path["mods/clientish.jar"].status == MatrixStatus.BLOCKER_NO_TARGET_BUILD
        assert (
            by_path["plugins/custom-spigot.jar"].status == MatrixStatus.WARNING_UNRESOLVED_CARRIED
        )
        assert not by_path["plugins/custom-spigot.jar"].is_blocker
        # Uninstalled optional dependencies emit no phantom matrix rows.
        assert "mods/a.jar#optional:opt-proj" not in by_path
        assert not any("#optional:" in path for path in by_path)
        assert not any(
            entry.status == MatrixStatus.WARNING
            and "Optional dependency" in (entry.detail or "")
            for entry in matrix.entries
        )
        with pytest.raises(UpgradeBlockerError):
            matrix.assert_no_blockers()

        matrix_excluded = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            excluded_paths=["mods/clientish.jar"],
        )
        assert not matrix_excluded.has_blockers
        matrix_excluded.assert_no_blockers()

    @pytest.mark.asyncio
    async def test_transitive_bfs_concrete_version_depth_and_caps(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        root_bytes = b"root-mod"
        sha256_r, sha512_r, _ = _hashes(root_bytes)
        cas.put_bytes(root_bytes)

        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.15.11"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/root.jar",
                    sha256=sha256_r,
                    sha512=sha512_r,
                    size=len(root_bytes),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    project_id="proj-root",
                    version_id="v-root-old",
                ),
            ),
        )
        client = _FakeModrinth(
            version_files={sha512_r: _ver("v-root-old", "proj-root", game_versions=("1.20.4",))},
            updates={
                sha512_r: _ver(
                    "v-root-new",
                    "proj-root",
                    deps=(
                        ModrinthDependency(
                            version_id=None,
                            project_id="proj-d1",
                            file_name=None,
                            dependency_type="required",
                        ),
                    ),
                )
            },
            project_versions={
                "proj-d1": [
                    _ver(
                        "v-d1",
                        "proj-d1",
                        filename="dep1.jar",
                        deps=(
                            ModrinthDependency(
                                version_id="v-d2-concrete",
                                project_id="proj-d2",
                                file_name=None,
                                dependency_type="required",
                            ),
                        ),
                    )
                ]
            },
            versions_by_id={
                "v-d2-concrete": _ver("v-d2-concrete", "proj-d2", filename="dep2.jar")
            },
        )
        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert not matrix.has_blockers
        assert matrix.bfs_depth_reached == 2
        assert matrix.bfs_projects_resolved == 2
        by_path = {e.path: e for e in matrix.entries}
        assert by_path["mods/dep1.jar"].status == MatrixStatus.ADD
        assert by_path["mods/dep2.jar"].status == MatrixStatus.ADD
        assert by_path["mods/dep2.jar"].required_by == ("mods/root.jar",)

        # Incompatible concrete version_id
        bad_client = _FakeModrinth(
            version_files={sha512_r: _ver("v-root-old", "proj-root", game_versions=("1.20.4",))},
            updates={
                sha512_r: _ver(
                    "v-root-new",
                    "proj-root",
                    deps=(
                        ModrinthDependency(
                            version_id="v-wrong-mc",
                            project_id="proj-d1",
                            file_name=None,
                            dependency_type="required",
                        ),
                    ),
                )
            },
            versions_by_id={
                "v-wrong-mc": _ver("v-wrong-mc", "proj-d1", game_versions=("1.20.1",))
            },
        )
        bad_matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=bad_client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert bad_matrix.blockers[0].status == MatrixStatus.BLOCKER_MISSING_TRANSITIVE_DEPENDENCY

        # auto_include_dependencies=False
        no_auto = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            auto_include_dependencies=False,
        )
        assert no_auto.blockers[0].status == MatrixStatus.BLOCKER_MISSING_DEPENDENCY

        # Depth > 8 cap
        chain_versions = {
            f"v-chain-{i}": _ver(
                f"v-chain-{i}",
                f"chain-{i}",
                filename=f"c{i}.jar",
                deps=(
                    ModrinthDependency(
                        version_id=f"v-chain-{i + 1}",
                        project_id=f"chain-{i + 1}",
                        file_name=None,
                        dependency_type="required",
                    ),
                ),
            )
            for i in range(1, 10)
        }
        deep_client = _FakeModrinth(
            version_files={sha512_r: _ver("v-root-old", "proj-root", game_versions=("1.20.4",))},
            updates={
                sha512_r: _ver(
                    "v-root-new",
                    "proj-root",
                    deps=(
                        ModrinthDependency(
                            version_id="v-chain-1",
                            project_id="chain-1",
                            file_name=None,
                            dependency_type="required",
                        ),
                    ),
                )
            },
            versions_by_id=chain_versions,
        )
        deep_matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=deep_client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert deep_matrix.blockers[0].status == MatrixStatus.BLOCKER_MISSING_TRANSITIVE_DEPENDENCY

    @pytest.mark.asyncio
    async def test_remaining_blockers_and_pack_short_circuit(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        pack_mod, user_mod, incompat_mod = b"pack-mod", b"user-loose-mod", b"incompat-mod"
        sha256_p, sha512_p, sha1_p = _hashes(pack_mod)
        sha256_u, sha512_u, _ = _hashes(user_mod)
        sha256_inc, sha512_inc, _ = _hashes(incompat_mod)
        for raw in (pack_mod, user_mod, incompat_mod):
            cas.put_bytes(raw)

        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.15.11"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/kept.jar",
                    sha256=sha256_p,
                    sha512=sha512_p,
                    sha1=sha1_p,
                    size=len(pack_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    project_id="proj-kept",
                    version_id="v-kept",
                ),
                LockfileFile(
                    path="mods/removed.jar",
                    sha256=sha256_inc,
                    sha512=sha512_inc,
                    size=len(incompat_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    project_id="proj-removed",
                    version_id="v-rem",
                ),
                LockfileFile(
                    path="mods/loose.jar",
                    sha256=sha256_u,
                    sha512=sha512_u,
                    size=len(user_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                ),
            ),
        )
        plan = InstallPlan(
            source="curseforge",
            project_id="100",
            version_id="200",
            version_label="v2",
            index_sha256="a" * 64,
            mc_version="1.21.1",
            loader_id="fabric",
            loader_version="0.16.0",
            files=(
                InstallPlanFile(
                    path="mods/kept.jar",
                    sha1=sha1_p,
                    sha512=sha512_p,
                    sha256=sha256_p,
                    size=len(pack_mod),
                    downloads=("https://cdn.modrinth.com/data/kept.jar",),
                    origin=Origin.MODRINTH,
                    project_id="proj-kept",
                    version_id="v-kept",
                ),
                InstallPlanFile(
                    path="mods/evil.jar",
                    sha1="b" * 40,
                    sha512="c" * 128,
                    size=50,
                    downloads=("https://evil.example.com/evil.jar",),
                    origin=Origin.MODRINTH,
                    project_id="proj-evil",
                    version_id="v-evil",
                ),
                InstallPlanFile(
                    path="mods/new.jar",
                    sha1="d" * 40,
                    sha512="e" * 128,
                    size=60,
                    downloads=("https://cdn.modrinth.com/data/new.jar",),
                    origin=Origin.MODRINTH,
                    project_id="proj-new",
                    version_id="v-new",
                ),
            ),
            overrides=(),
            manual_blockers=(
                ManualDownloadBlocker(
                    path="mods/manual.jar",
                    filename="manual.jar",
                    project_id=99,
                    file_id=101,
                    webpage_url="https://www.curseforge.com/minecraft/mc-mods/manual",
                ),
            ),
        )
        client = _FakeModrinth(
            version_files={sha512_u: _ver("v-u-old", "proj-u", game_versions=("1.20.4",))},
            updates={
                sha512_u: _ver(
                    "v-u-new",
                    "proj-u",
                    filename="loose.jar",
                    deps=(
                        ModrinthDependency(
                            version_id=None,
                            project_id="proj-new",
                            file_name=None,
                            dependency_type="incompatible",
                        ),
                    ),
                )
            },
        )
        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            target_install_plan=plan,
        )
        assert client.lookup_updates_calls == [[sha512_u]]
        by_path = {e.path: e for e in matrix.entries}
        assert by_path["mods/kept.jar"].status == MatrixStatus.UNCHANGED
        assert by_path["mods/removed.jar"].status == MatrixStatus.REMOVE
        assert by_path["mods/new.jar"].status == MatrixStatus.ADD
        assert by_path["mods/evil.jar"].status == MatrixStatus.BLOCKER_UNTRUSTED_HOST
        assert by_path["mods/manual.jar"].status == MatrixStatus.BLOCKER_MANUAL_DOWNLOAD_REQUIRED
        assert by_path["mods/loose.jar"].status == MatrixStatus.BLOCKER_INCOMPATIBLE

    def test_upgrade_merge_rules_conflicts_and_per_file_base_advancement(
        self, tmp_path: Path
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        base_blobs = {
            "spigot.yml": (
                b"commands:\n"
                b"  silent-commandblock-console-worlds:\n"
                b"    - world\n"
                b"  other-ordered:\n"
                b"    - a\n"
                b"    - b\n"
            ),
            "config/items.json": json.dumps({"entries": [{"id": "sword", "dmg": 5}]}).encode(),
            "config/custom.json5": b"{\n  a: 1,\n  b: 2,\n  c: 3,\n}\n",
            "config/bad.yml": b"good: true\n",
        }
        base_overrides = store_base_overrides_in_cas(cas, base_blobs)
        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="100"),
            base_overrides=base_overrides,
            files=(),
        )
        ours_files = {
            "spigot.yml": (
                b"commands:\n"
                b"  silent-commandblock-console-worlds:\n"
                b"    - world\n"
                b"    - world_nether\n"
                b"  other-ordered:\n"
                b"    - a\n"
                b"    - b\n"
            ),
            "config/items.json": json.dumps(
                {"entries": [{"id": "sword", "dmg": 7}, {"id": "bow", "dmg": 4}]}
            ).encode(),
            "config/custom.json5": b"{\n  a: 10,\n  b: 2,\n  c: 3,\n}\n",
            "config/bad.yml": b":::not-valid-yaml:::\n[",
        }
        theirs_overrides = {
            "spigot.yml": (
                b"commands:\n"
                b"  silent-commandblock-console-worlds:\n"
                b"    - world\n"
                b"    - world_the_end\n"
                b"  other-ordered:\n"
                b"    - a\n"
                b"    - b\n"
            ),
            "config/items.json": json.dumps(
                {"entries": [{"id": "sword", "dmg": 5}, {"id": "shield", "dmg": 1}]}
            ).encode(),
            "config/custom.json5": b"{\n  a: 1,\n  b: 2,\n  c: 30,\n}\n",
            "config/bad.yml": b"good: false\n",
        }

        res = merge_upgrade_configs(
            cas=cas,
            current_lockfile=lockfile,
            ours_files=ours_files,
            theirs_overrides=theirs_overrides,
        )
        assert res.status == "clean"
        assert "config/bad.yml" in res.fallback_paths
        assert "config/bad.yml" not in res.cleanly_resolved_paths
        assert res.new_base_overrides["spigot.yml"] != base_overrides["spigot.yml"]
        assert res.new_base_overrides["config/items.json"] != base_overrides["config/items.json"]
        assert (
            res.new_base_overrides["config/custom.json5"] != base_overrides["config/custom.json5"]
        )
        assert res.new_base_overrides["config/bad.yml"] == base_overrides["config/bad.yml"]

        by_id = {
            x["id"]: x for x in json.loads(res.merged_files["config/items.json"])["entries"]
        }
        assert by_id["sword"]["dmg"] == 7
        assert "bow" in by_id and "shield" in by_id
        assert b"a: 10" in res.merged_files["config/custom.json5"]
        assert b"c: 30" in res.merged_files["config/custom.json5"]

        # Ordered scalar array conflict -> needs_resolution & export refused
        conflict_ours = {
            "spigot.yml": (
                b"commands:\n  silent-commandblock-console-worlds:\n    - world\n"
                b"  other-ordered:\n    - x\n"
            )
        }
        conflict_theirs = {
            "spigot.yml": (
                b"commands:\n  silent-commandblock-console-worlds:\n    - world\n"
                b"  other-ordered:\n    - y\n"
            )
        }
        res_conf = merge_upgrade_configs(
            cas=cas,
            current_lockfile=lockfile,
            ours_files=conflict_ours,
            theirs_overrides=conflict_theirs,
        )
        assert res_conf.status == "needs_resolution"
        tree = tmp_path / "tree"
        tree.mkdir()
        with pytest.raises(MergeConflictError):
            assert_tree_ready_for_upgrade_export(tree, res_conf)

        (tree / "config").mkdir()
        (tree / "config" / "note.txt").write_text(
            "<<<<<<< ours\na\n=======\nb\n>>>>>>> theirs\n", encoding="utf-8"
        )
        with pytest.raises(ConflictError):
            assert_tree_ready_for_upgrade_export(tree)

        res_fixed = merge_upgrade_configs(
            cas=cas,
            current_lockfile=lockfile,
            ours_files=conflict_ours,
            theirs_overrides=conflict_theirs,
            resolved_conflicts={
                "spigot.yml": (
                    b"commands:\n  silent-commandblock-console-worlds:\n    - world\n"
                    b"  other-ordered:\n    - x\n    - y\n"
                )
            },
        )
        assert res_fixed.status == "clean"
        assert "spigot.yml" in res_fixed.cleanly_resolved_paths
        assert res_fixed.new_base_overrides["spigot.yml"] == _sha256(
            conflict_theirs["spigot.yml"]
        )

    @pytest.mark.asyncio
    async def test_matrix_parent_loader_chain_project_fallback_and_keep_paths(
        self, tmp_path: Path
    ) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        spigot_old, spigot_new, legacy_old = (
            b"spigot-plugin-v1",
            b"spigot-plugin-v2",
            b"legacy-plugin-v1",
        )
        s_sha256, s_sha512, s_sha1 = _hashes(spigot_old)
        _, sn_sha512, sn_sha1 = _hashes(spigot_new)
        l_sha256, l_sha512, l_sha1 = _hashes(legacy_old)
        cas.put_bytes(spigot_old)
        cas.put_bytes(legacy_old)

        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="latest"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="plugins/SpigotFallback.jar",
                    sha256=s_sha256,
                    size=len(spigot_old),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=s_sha512,
                    sha1=s_sha1,
                    project_id="spigot-fallback",
                    version_id="v1",
                ),
                LockfileFile(
                    path="plugins/KeptLegacy.jar",
                    sha256=l_sha256,
                    size=len(legacy_old),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=l_sha512,
                    sha1=l_sha1,
                    project_id="kept-legacy",
                    version_id="v1",
                ),
            ),
        )
        fallback_rec = ModrinthVersionRecord(
            version_id="spigot-v2",
            project_id="spigot-fallback",
            name="SpigotFallback 2.0",
            version_number="2.0.0",
            version_type="release",
            game_versions=("1.21",),
            loaders=("spigot",),
            environment="server_only",
            files=(
                PluginFile(
                    url="https://cdn.modrinth.com/data/spigot-fallback/2.0/SpigotFallback.jar",
                    filename="SpigotFallback.jar",
                    size_bytes=len(spigot_new),
                    sha1=sn_sha1,
                    sha512=sn_sha512,
                    primary=True,
                ),
            ),
            dependencies=(),
            date_published="2025-01-01T00:00:00Z",
        )
        client = _FakeModrinth(updates={}, project_versions={"spigot-fallback": [fallback_rec]})
        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="paper", version="latest"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            keep_paths=["plugins/KeptLegacy.jar"],
        )
        assert client.lookup_update_loaders == [["paper"], ["spigot"], ["bukkit"]]
        assert not matrix.has_blockers
        matrix.assert_no_blockers()
        assert matrix.kept_paths == ("plugins/KeptLegacy.jar",)

        by_path = {e.path: e for e in matrix.entries}
        fb = by_path["plugins/SpigotFallback.jar"]
        assert fb.status == MatrixStatus.CARRIED
        assert fb.action_label == "will_upgrade"
        assert fb.target_version_id == "spigot-v2"

        kept = by_path["plugins/KeptLegacy.jar"]
        assert kept.status == MatrixStatus.CARRIED
        assert kept.kept_by_operator is True
        assert kept.action_label == "kept_current"
        assert kept.is_blocker is False
        assert kept.target_sha256 == l_sha256

        restored = CompatibilityMatrix.from_dict(matrix.to_dict())
        assert restored.kept_paths == ("plugins/KeptLegacy.jar",)
        restored_kept = {e.path: e for e in restored.entries}["plugins/KeptLegacy.jar"]
        assert restored_kept.kept_by_operator is True
        assert restored_kept.action_label == "kept_current"
        assert restored_kept.has_compatible_build is False

    @pytest.mark.asyncio
    async def test_matrix_keep_paths_resolves_pack_and_missing_project_id_blockers(
        self, tmp_path: Path
    ) -> None:
        from app.modules.versioning.infrastructure.modpack_parser import (
            InstallPlan,
            InstallPlanFile,
            ManualDownloadBlocker,
        )

        cas = ArtifactCas(tmp_path / "cas")
        orphan_mod = b"orphan-mod-bytes-v1"
        pack_mod = b"pack-manual-mod-v1"
        o_sha256, o_sha512, o_sha1 = _hashes(orphan_mod)
        p_sha256, p_sha512, p_sha1 = _hashes(pack_mod)
        cas.put_bytes(orphan_mod)
        cas.put_bytes(pack_mod)

        # 1. Hash-only pipeline: incompatible Modrinth mod with missing src_project_id
        lockfile_orphan = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/OrphanMod.jar",
                    sha256=o_sha256,
                    size=len(orphan_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=o_sha512,
                    sha1=o_sha1,
                    project_id=None,
                    version_id=None,
                ),
            ),
        )
        client = _FakeModrinth(updates={})
        blocked_matrix = await build_compatibility_matrix(
            lockfile_orphan,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="fabric", version="0.16.9"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert blocked_matrix.has_blockers is True
        orphan_entry = blocked_matrix.entries[0]
        assert orphan_entry.status == MatrixStatus.BLOCKER_NO_TARGET_BUILD
        assert orphan_entry.has_compatible_build is False

        kept_matrix = await build_compatibility_matrix(
            lockfile_orphan,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="fabric", version="0.16.9"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            keep_paths=["mods/OrphanMod.jar"],
        )
        assert kept_matrix.has_blockers is False
        kept_entry = kept_matrix.entries[0]
        assert kept_entry.kept_by_operator is True
        assert kept_entry.is_blocker is False
        assert kept_entry.has_compatible_build is False
        restored = CompatibilityMatrix.from_dict(kept_matrix.to_dict())
        assert restored.has_blockers is False
        assert restored.entries[0].has_compatible_build is False

        # 2. Pack A -> B short-circuit honors keep_paths for unresolved manual/untrusted blockers
        lockfile_pack = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/ManualPackMod.jar",
                    sha256=p_sha256,
                    size=len(pack_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.CURSEFORGE,
                    sha512=p_sha512,
                    sha1=p_sha1,
                    project_id=None,
                    version_id=None,
                ),
            ),
        )
        target_plan = InstallPlan(
            source="curseforge",
            project_id="99",
            version_id="100",
            version_label="2.0",
            index_sha256="a" * 64,
            mc_version="1.21.4",
            loader_id="fabric",
            loader_version="0.16.9",
            files=(
                InstallPlanFile(
                    path="mods/ManualPackMod.jar",
                    sha1=p_sha1,
                    sha512=p_sha512,
                    sha256=p_sha256,
                    size=len(pack_mod),
                    downloads=("https://untrusted.example.invalid/mod.jar",),
                    origin=Origin.CURSEFORGE,
                ),
            ),
            manual_blockers=(
                ManualDownloadBlocker(
                    path="mods/ManualPackMod.jar",
                    filename="ManualPackMod.jar",
                    project_id=99,
                    file_id=100,
                    webpage_url="https://example.com/mod",
                    expected_size=len(pack_mod),
                    expected_sha1=p_sha1,
                    expected_sha512=p_sha512,
                ),
            ),
            overrides=(),
        )
        pack_kept_matrix = await build_compatibility_matrix(
            lockfile_pack,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="fabric", version="0.16.9"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
            target_install_plan=target_plan,
            keep_paths=["mods/ManualPackMod.jar"],
        )
        assert pack_kept_matrix.has_blockers is False
        pack_entry = {e.path: e for e in pack_kept_matrix.entries}["mods/ManualPackMod.jar"]
        assert pack_entry.kept_by_operator is True
        assert pack_entry.is_blocker is False

        # 3. Phantom #optional: entries never contribute to has_blockers
        phantom = MatrixEntry(
            path="plugins/ViaVersion.jar#optional:NpvuJQoq",
            status=MatrixStatus.BLOCKER_NO_TARGET_BUILD,
            origin="modrinth",
        )
        matrix_with_phantom = CompatibilityMatrix(
            source_mc="1.20.4",
            target_mc="1.21.4",
            source_loader=LoaderRef(id="paper", version="1"),
            target_loader=LoaderRef(id="paper", version="2"),
            entries=(phantom,),
        )
        assert matrix_with_phantom.has_blockers is False
        assert matrix_with_phantom.blockers == ()

    @pytest.mark.asyncio
    async def test_root_server_jar_excluded_and_purpur_native_loader(self, tmp_path: Path) -> None:
        cas = ArtifactCas(tmp_path / "cas")
        server_jar, plugin_old, plugin_new = (
            b"purpur-1.21.11-core-jar",
            b"veinminer-plugin-v1",
            b"veinminer-plugin-v2",
        )
        sj_sha256, sj_sha512, sj_sha1 = _hashes(server_jar)
        p_sha256, p_sha512, p_sha1 = _hashes(plugin_old)
        _, pn_sha512, pn_sha1 = _hashes(plugin_new)
        cas.put_bytes(server_jar)
        cas.put_bytes(plugin_old)

        lockfile = LockfileV21(
            format=2,
            mc="1.21.11",
            loader=LoaderRef(id="purpur", version="latest"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="server.jar",
                    sha256=sj_sha256,
                    size=len(server_jar),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                    sha512=sj_sha512,
                    sha1=sj_sha1,
                ),
                LockfileFile(
                    path="plugins/veinminer.jar",
                    sha256=p_sha256,
                    size=len(plugin_old),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=p_sha512,
                    sha1=p_sha1,
                    project_id="veinminer",
                    version_id="v1",
                ),
            ),
        )
        update_rec = ModrinthVersionRecord(
            version_id="v2",
            project_id="veinminer",
            name="Veinminer 2.0",
            version_number="2.0.0",
            version_type="release",
            game_versions=("1.21.4",),
            loaders=("paper",),
            environment="server_only",
            files=(
                PluginFile(
                    url="https://cdn.modrinth.com/data/veinminer/2.0/veinminer.jar",
                    filename="veinminer.jar",
                    size_bytes=len(plugin_new),
                    sha1=pn_sha1,
                    sha512=pn_sha512,
                    primary=True,
                ),
            ),
            dependencies=(),
            date_published="2025-02-01T00:00:00Z",
        )
        client = _FakeModrinth(updates={p_sha512: update_rec})
        matrix = await build_compatibility_matrix(
            lockfile,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="purpur", version="latest"),
            modrinth_client=client,  # type: ignore[arg-type]
            cas=cas,
        )
        assert client.lookup_files_calls == [[p_sha512]]
        assert client.lookup_update_loaders == [["purpur", "paper"]]
        assert [e.path for e in matrix.entries] == ["plugins/veinminer.jar"]
        assert matrix.entries[0].status == MatrixStatus.CARRIED
        assert not matrix.has_blockers

        assert (
            PlanUpgradeRequest(
                target_mc="1.21.4", target_loader_id="purpur", target_loader_version="latest"
            ).target_loader_id
            == "purpur"
        )
        assert (
            LecPrewarmRequest(
                loader_id="purpur", mc_version="1.21.4", loader_version="latest"
            ).lec_key
            == "purpur/1.21.4/latest"
        )
        parts = parse_lec_key("purpur/1.21.4/latest")
        assert (parts.loader, parts.mc, parts.version) == ("purpur", "1.21.4", "latest")
        assert "purpur" in ALLOWED_LEC_TREES

    @pytest.mark.asyncio
    async def test_orphaned_rolling_back_prev_tree_cleaned_while_completed_until_confirm_blocks(
        self, tmp_path: Path
    ) -> None:
        server_root = tmp_path / "srv-1"
        server_root.mkdir()
        prev_dir = tmp_path / "srv-1.prev"
        prev_dir.mkdir()
        (prev_dir / "old.txt").write_text("old", encoding="utf-8")

        class _FakePathGuard:
            def validate_swap_path(
                self,
                _server_id: str,
                candidate: str,
                *,
                field: str = "",
                live_root: str | None = None,
            ) -> Path:
                del field, live_root
                return Path(candidate)

        class _FakeRepo:
            def __init__(self, records: list[SimpleNamespace]) -> None:
                self.records = records
                self.updated: list[tuple[str, str, bool]] = []
                self.cleaned: list[str] = []

            async def list_retained_previous_trees(self) -> list[SimpleNamespace]:
                return list(self.records)

            async def transition(
                self,
                journal_id: str,
                *,
                fencing_token: int,
                phase: str,
                error: str | None = None,
            ) -> None:
                del fencing_token, error
                is_term = phase in ("COMPLETED", "ROLLED_BACK", "FAILED_CLEAN", "UPGRADE_CONFIRMED")
                self.updated.append((journal_id, phase, is_term))

            async def mark_previous_tree_cleaned(self, journal_id: str) -> None:
                self.cleaned.append(journal_id)

        orphan = SimpleNamespace(
            journal_id="j-orphan",
            server_id="srv-1",
            fencing_token=1,
            phase="ROLLING_BACK",
            terminal=False,
            retention_policy=RETENTION_UNTIL_CONFIRM,
            live_path=str(server_root),
            previous_path=str(prev_dir),
            staging_path=str(prev_dir),
            used_exchange=False,
            error="RCON client not connected",
        )
        repo = _FakeRepo([orphan])
        svc = object.__new__(RefreshOrchestrator)
        svc._repository = repo
        svc._path_guard = _FakePathGuard()

        removed = await svc.prepare_prior_previous_tree(
            "srv-1", retention_policy=RETENTION_UNTIL_CONFIRM
        )
        assert str(prev_dir) in removed
        assert not prev_dir.exists()
        assert repo.updated == [("j-orphan", "FAILED_CLEAN", True)]
        assert repo.cleaned == ["j-orphan"]

        pinned_prev = tmp_path / "srv-1-pinned.prev"
        pinned_prev.mkdir()
        (pinned_prev / "keep.txt").write_text("keep", encoding="utf-8")
        pinned = SimpleNamespace(
            journal_id="j-pinned",
            server_id="srv-1",
            fencing_token=1,
            phase="COMPLETED",
            terminal=True,
            retention_policy=RETENTION_UNTIL_CONFIRM,
            live_path=str(server_root),
            previous_path=str(pinned_prev),
            staging_path=str(pinned_prev),
            used_exchange=False,
            error=None,
        )
        svc._repository = _FakeRepo([pinned])
        with pytest.raises(ConflictError, match="still awaiting confirmation") as blocked:
            await svc.prepare_prior_previous_tree("srv-1", retention_policy=RETENTION_UNTIL_CONFIRM)
        assert "j-pinned" not in str(blocked.value)
        assert str(pinned_prev) not in str(blocked.value)
        assert "until_confirm" not in str(blocked.value)


# ===========================================================================
# 7. Upgrade Orchestration & execute_simple_upgrade RCON Self-Healing
# ===========================================================================


@_POSIX_ONLY
class TestUpgradeOrchestration:
    @pytest.mark.asyncio
    async def test_blocker_aborts_before_branch_or_staging_and_manual_upload_clears(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "srv-blk"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        await _seed_orch_server(server_id, "simple", server_root)

        mod_old = b"old-mod-jar"
        sha256_o, sha512_o, sha1_o = _hashes(mod_old)
        upgrade_env.cas.put_bytes(mod_old)
        LockfileService(upgrade_env.layout).write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.20.4",
                loader=LoaderRef(id="fabric", version="0.15.11"),
                base_overrides={},
                files=(
                    LockfileFile(
                        path="mods/existing.jar",
                        sha256=sha256_o,
                        sha512=sha512_o,
                        sha1=sha1_o,
                        size=len(mod_old),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.MODRINTH,
                        project_id="proj-e",
                        version_id="ver-e",
                    ),
                ),
            ),
        )

        manual_payload = b"manual-curseforge-jar"
        _, m_sha512, m_sha1 = _hashes(manual_payload)
        plan = InstallPlan(
            source="curseforge",
            project_id="1",
            version_id="2",
            version_label="v2",
            index_sha256="a" * 64,
            mc_version="1.21.1",
            loader_id="fabric",
            loader_version="0.16.0",
            files=(),
            overrides=(),
            manual_blockers=(
                ManualDownloadBlocker(
                    path="mods/manual.jar",
                    filename="manual.jar",
                    project_id=10,
                    file_id=20,
                    webpage_url="https://www.curseforge.com/x",
                    expected_size=len(manual_payload),
                    expected_sha1=m_sha1,
                    expected_sha512=m_sha512,
                ),
            ),
        )
        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
        )
        upgrade, _ = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            mode="simple",
            target_install_plan=plan,
            ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
        )
        assert str(upgrade.status) == "awaiting_manual_uploads"

        with pytest.raises(UpgradeBlockerError):
            await svc.execute_simple_upgrade(
                str(upgrade.id),
                server_root=server_root,
                refresh_service=None,  # type: ignore[arg-type]
            )
        assert not server_root.with_name(f"{server_root.name}.staging").exists()

        with pytest.raises(UpgradeBlockerError):
            await svc.prepare_advanced_upgrade_branch(str(upgrade.id), server_root=server_root)
        assert not (upgrade_env.layout.repo_dir(server_id) / "repo.git").exists()

        updated = await svc.resolve_manual_upload(
            str(upgrade.id), file_id=20, data=manual_payload
        )
        assert str(updated.status) == "planned"

    @pytest.mark.asyncio
    async def test_version_bump_promotion_in_live_refresh_service(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "srv-promo"
        live = upgrade_env.servers_root / server_id
        staging = upgrade_env.servers_root / f"{server_id}.staging"
        live.mkdir(parents=True)
        (live / "world").mkdir()
        (live / "world" / "data.txt").write_text("v1", encoding="utf-8")
        (live / "eula.txt").write_text("eula=true\n", encoding="utf-8")

        lf1 = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.15.11"),
            base_overrides={},
            files=(),
        )
        lf2 = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(),
        )

        def _stage(
            staging_dir: Path, commit_sha: str, *, export_id: str, fencing_verifier: Any
        ) -> None:
            del commit_sha, export_id
            staging_dir.mkdir(parents=True, exist_ok=True)
            (staging_dir / "eula.txt").write_text("eula=true\n", encoding="utf-8")
            fencing_verifier()

        backup = _FakeBackupService()
        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=backup,
            runtime=_FakeRuntime(),
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
            stage_export=_stage,
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
        )
        req = LiveRefreshRequest(
            server_id=server_id,
            live_dir=live,
            staging_dir=staging,
            export_bytes=10,
            retention_policy=RETENTION_UNTIL_HEALTH_GATE,
            deployed_lockfile=lf1,
            target_lockfile=lf2,
        )
        assert req.is_full_upgrade is True
        res = await refresh_svc.refresh(req)
        assert res.rolled_back is False
        assert res.journal.retention_policy == RETENTION_UNTIL_CONFIRM
        assert res.journal.previous_tree_retained is True
        assert backup.pinned[res.pre_upgrade_backup_id] is False

        confirmed = await refresh_svc.confirm_upgrade_unpin(server_id, res.journal.journal_id)
        assert confirmed.phase == "UPGRADE_CONFIRMED"
        assert backup.pinned[res.pre_upgrade_backup_id] is False

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("offline_addon_catalog")
    async def test_advanced_upgrade_flow_template_cleanup_backup_before_merge_and_rollback(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "srv-adv"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        (server_root / "world").mkdir()
        (server_root / "world" / "data.txt").write_text("live-world-v1", encoding="utf-8")
        (server_root / "config").mkdir()
        (server_root / "config" / "app.yml").write_text("setting: old\n", encoding="utf-8")
        (server_root / "secrets.txt").write_text("ok\n", encoding="utf-8")
        await _seed_orch_server(server_id, "advanced", server_root)

        lec_old = "fabric/1.20.4/0.15.11/1.0.1"
        lec_new = "fabric/1.21.1/0.16.0/1.0.1"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)

        mod_old, mod_new = b"mod-old-jar", b"mod-new-jar"
        sha256_o, sha512_o, sha1_o = _hashes(mod_old)
        _, sha512_n, sha1_n = _hashes(mod_new)
        upgrade_env.cas.put_bytes(mod_old)

        base_overrides = store_base_overrides_in_cas(
            upgrade_env.cas, {"config/app.yml": b"setting: old\n"}
        )
        initial_lf = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.15.11"),
            base_overrides=base_overrides,
            lec=LecRef(key=lec_old),
            files=(
                LockfileFile(
                    path="mods/demo.jar",
                    sha256=sha256_o,
                    sha512=sha512_o,
                    sha1=sha1_o,
                    size=len(mod_old),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    project_id="proj-demo",
                    version_id="ver-old",
                ),
            ),
        )
        prev_main_sha = GitRepositoryService(upgrade_env.layout).initialize(
            server_id, server_root, initial_lf
        ).main_sha
        (server_root / "secret-c.json").write_text('{"token":"v1"}', encoding="utf-8")

        fake_modrinth = _FakeModrinth(
            version_files={
                sha512_o: _ver(
                    "ver-old", "proj-demo", game_versions=("1.20.4",), filename="demo.jar"
                )
            },
            updates={
                sha512_o: _ver(
                    "ver-new",
                    "proj-demo",
                    filename="demo.jar",
                    url="https://cdn.modrinth.com/data/demo/demo-2.0.jar",
                    sha1=sha1_n,
                    sha512=sha512_n,
                )
            },
        )

        async def fake_download(
            _url: str, cas: ArtifactCas, **_kwargs: Any
        ) -> VerifiedDownloadResult:
            dig = cas.put_bytes(mod_new)
            return VerifiedDownloadResult(
                sha256=dig,
                sha512=sha512_n,
                sha1=sha1_n,
                size=len(mod_new),
                final_url="https://cdn.modrinth.com/data/demo/demo-2.0.jar",
                redirect_count=0,
            )

        events: list[str] = []
        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=fake_modrinth,  # type: ignore[arg-type]
            data_template_service=_FakeDataTemplateService(upgrade_env.layout, events=events),  # type: ignore[arg-type]
            branch_runtime_service=_FakeBranchRuntimeService(events=events),  # type: ignore[arg-type]
            download_to_cas=fake_download,
        )
        upgrade, matrix = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            mode="advanced",
            server_root=server_root,
            target_lec_key=lec_new,
        )
        assert not matrix.has_blockers

        prepared = await svc.prepare_advanced_upgrade_branch(
            str(upgrade.id),
            server_root=server_root,
            target_overrides={"config/app.yml": b"setting: new\n"},
        )
        assert str(prepared.status) == "staging"
        assert str(prepared.upgrade_branch) == "upgrade-1.21.1"

        start_res = await svc.start_advanced_upgrade_test(
            str(upgrade.id), server_root=server_root
        )
        assert start_res.data_template_id is not None
        tpl_dir = upgrade_env.layout.data_templates_dir(server_id) / start_res.data_template_id
        assert tpl_dir.is_dir()

        backup = _FakeBackupService(events=events)
        runtime = _FakeRuntime(events=events)
        class_c_svc = ClassCSnapshotService(upgrade_env.layout)
        orig_create_snap = class_c_svc.create_snapshot

        def tracked_snap(*args: Any, **kwargs: Any) -> Any:
            events.append("class_c_snapshot")
            return orig_create_snap(*args, **kwargs)

        class_c_svc.create_snapshot = tracked_snap  # type: ignore[method-assign]
        clean_export = CleanExportService(upgrade_env.layout, cas=upgrade_env.cas)
        branch_svc = GitBranchService(upgrade_env.layout)

        def stage_export(
            staging: Path, commit_sha: str, *, export_id: str, fencing_verifier: Any
        ) -> None:
            events.append(f"stage_export:{commit_sha}")
            main_wt = branch_svc.get_branch(server_id, server_root, "main")
            assert main_wt is not None and main_wt.worktree_path is not None
            committed_lf = parse_lockfile(
                (main_wt.worktree_path / "onx-jars.lock.json").read_bytes()
            )
            clean_export.export(
                CleanExportRequest(
                    server_id=server_id,
                    server_root=server_root,
                    commit_sha=commit_sha,
                    destination=staging,
                    lockfile=committed_lf,
                    export_id=export_id,
                ),
                fencing_verifier=fencing_verifier,
            )

        def reset_main(sid: str, sha: str) -> None:
            events.append(f"reset_main:{sha}")
            runner = branch_svc.open_runner(sid, server_root)
            runner.run("update-ref", "refs/heads/main", sha)
            main_wt = branch_svc.get_branch(sid, server_root, "main")
            if main_wt and main_wt.worktree_path:
                runner.run("reset", "--hard", sha, cwd=main_wt.worktree_path)

        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            class_c_service=class_c_svc,
            backup_service=backup,
            runtime=runtime,
            stage_export=stage_export,
            reset_main_ref=reset_main,
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
        )

        # 1. Fail Test Boot -> triad rollback + main reset + mutated template deleted
        res_fail = await svc.apply_advanced_upgrade_to_live(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(
                passed=False, failed_step="nbt_data_version", reason="bad nbt"
            ),  # type: ignore[arg-type]
        )
        assert res_fail.rolled_back is True
        assert not tpl_dir.exists()
        assert not (server_root / "world" / "mutated_by_test.txt").exists()
        assert (server_root / "world" / "data.txt").read_text(encoding="utf-8") == "live-world-v1"
        assert (server_root / "config" / "app.yml").read_text(encoding="utf-8") == "setting: old\n"
        main_after_fail = branch_svc.get_branch(server_id, server_root, "main")
        assert main_after_fail is not None and main_after_fail.sha == prev_main_sha
        assert events.index("runtime_stop") < events.index("class_c_snapshot")
        backup_event = f"backup_create:{res_fail.pre_upgrade_backup_id}"
        assert events.index("runtime_stop") < events.index(backup_event)
        stage_idx = next(i for i, e in enumerate(events) if e.startswith("stage_export:"))
        assert events.index(backup_event) < stage_idx
        assert events.index("class_c_snapshot") < stage_idx

        # 2. Pass Test Boot -> confirmed immediately without pinning artifacts
        res_pass = await svc.apply_advanced_upgrade_to_live(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
        )
        assert res_pass.rolled_back is False
        assert (server_root / "config" / "app.yml").read_text(encoding="utf-8") == "setting: new\n"
        row_pinned = await svc._upgrade_repo.get(str(upgrade.id))
        assert row_pinned is not None
        assert str(row_pinned.status) == "confirmed"
        assert bool(row_pinned.pinned_until_confirm) is False
        assert backup.pinned[res_pass.pre_upgrade_backup_id] is False

        confirmed = await svc.confirm_upgrade_and_unpin(
            str(upgrade.id), refresh_service=refresh_svc
        )
        assert str(confirmed.status) == "confirmed"
        assert bool(confirmed.pinned_until_confirm) is False
        assert backup.pinned[res_pass.pre_upgrade_backup_id] is False

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("offline_addon_catalog")
    async def test_simple_mode_5_step_swap_rollback_and_confirm(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "srv-simp"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        (server_root / "world").mkdir()
        (server_root / "world" / "data.txt").write_text("simple-world-v1", encoding="utf-8")
        (server_root / "config").mkdir()
        (server_root / "config" / "simple.yml").write_text("mode: live_edit\n", encoding="utf-8")
        (server_root / "mods").mkdir()
        mod_old, mod_new = b"simple-old-mod", b"simple-new-mod"
        (server_root / "mods" / "simple.jar").write_bytes(mod_old)
        sha256_o, sha512_o, sha1_o = _hashes(mod_old)
        _, sha512_n, sha1_n = _hashes(mod_new)
        upgrade_env.cas.put_bytes(mod_old)
        await _seed_orch_server(server_id, "simple", server_root)

        lec_old = "fabric/1.20.4/0.15.11/1.0.1"
        lec_new = "fabric/1.21.1/0.16.0/1.0.1"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)

        base_overrides = store_base_overrides_in_cas(
            upgrade_env.cas, {"config/simple.yml": b"mode: old\n"}
        )
        lock_svc = LockfileService(upgrade_env.layout)
        lock_svc.write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.20.4",
                loader=LoaderRef(id="fabric", version="0.15.11"),
                base_overrides=base_overrides,
                lec=LecRef(key=lec_old),
                files=(
                    LockfileFile(
                        path="mods/simple.jar",
                        sha256=sha256_o,
                        sha512=sha512_o,
                        sha1=sha1_o,
                        size=len(mod_old),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.MODRINTH,
                        project_id="proj-s",
                        version_id="ver-s-old",
                    ),
                ),
            ),
        )
        fake_modrinth = _FakeModrinth(
            version_files={
                sha512_o: _ver(
                    "ver-s-old", "proj-s", game_versions=("1.20.4",), filename="simple.jar"
                )
            },
            updates={
                sha512_o: _ver(
                    "ver-s-new",
                    "proj-s",
                    filename="simple.jar",
                    url="https://cdn.modrinth.com/data/s/simple-2.0.jar",
                    sha1=sha1_n,
                    sha512=sha512_n,
                )
            },
        )

        async def fake_download(
            _url: str, cas: ArtifactCas, **_kwargs: Any
        ) -> VerifiedDownloadResult:
            dig = cas.put_bytes(mod_new)
            return VerifiedDownloadResult(
                sha256=dig,
                sha512=sha512_n,
                sha1=sha1_n,
                size=len(mod_new),
                final_url="https://cdn.modrinth.com/data/s/simple-2.0.jar",
                redirect_count=0,
            )

        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=fake_modrinth,  # type: ignore[arg-type]
            download_to_cas=fake_download,
        )
        upgrade, _ = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            mode="simple",
            target_lec_key=lec_new,
            ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
        )
        backup = _FakeBackupService()
        runtime = _FakeRuntime()
        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=backup,
            runtime=runtime,
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
        )

        # 1. Conflict aborts before stopping live or creating .staging
        with pytest.raises(MergeConflictError):
            await svc.execute_simple_upgrade(
                str(upgrade.id),
                server_root=server_root,
                refresh_service=refresh_svc,
                target_overrides={"config/simple.yml": b"mode: conflict\n"},
            )
        assert not server_root.with_name(f"{server_root.name}.staging").exists()
        assert runtime.running is True

        # 2. Failed Test Boot rolls back root AND restores previous host lockfile
        res_fail = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(
                passed=False, failed_step="stdout_done_regex", reason="no done"
            ),  # type: ignore[arg-type]
            target_overrides={"config/simple.yml": b"mode: new\n"},
            resolved_conflicts={"config/simple.yml": b"mode: new\n"},
        )
        assert res_fail.rolled_back is True
        assert (server_root / "mods" / "simple.jar").read_bytes() == mod_old
        assert (server_root / "config" / "simple.yml").read_text(encoding="utf-8") == (
            "mode: live_edit\n"
        )
        restored_lf = lock_svc.read(server_id)
        assert restored_lf is not None and restored_lf.mc == "1.20.4"

        # 3. Clean Simple upgrade -> st_nlink == 1, .onx-complete.json, emergency rollback
        res_ok = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
            target_overrides={"config/simple.yml": b"mode: new\n"},
            resolved_conflicts={"config/simple.yml": b"mode: new\n"},
            panel_properties={"server-port": "25577", "rcon.password": "${ONX_SECRET_RCON}"},
            secrets={"RCON": "s3cr3t"},
        )
        assert res_ok.rolled_back is False
        assert (server_root / "mods" / "simple.jar").read_bytes() == mod_new
        assert (server_root / "mods" / "simple.jar").lstat().st_nlink == 1
        assert (server_root / ".onx-complete.json").is_file()
        props_text = (server_root / "server.properties").read_text(encoding="utf-8")
        assert "server-port=25577" in props_text
        assert "rcon.password=s3cr3t" in props_text
        updated_lf = lock_svc.read(server_id)
        assert updated_lf is not None and updated_lf.mc == "1.21.1"

        await svc.emergency_rollback_upgrade(str(upgrade.id), refresh_service=refresh_svc)
        assert (server_root / "mods" / "simple.jar").read_bytes() == mod_old
        lf_after_emg = lock_svc.read(server_id)
        assert lf_after_emg is not None and lf_after_emg.mc == "1.20.4"

    @pytest.mark.asyncio
    async def test_upgrade_branch_collision_suffix_and_upsert_hook(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "srv-branch-collision"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True, exist_ok=True)
        await _seed_orch_server(server_id, "advanced", server_root)
        lec_old = "fabric/1.20.4/0.16.0/1.0.1"
        lec_new = "fabric/1.21.4/0.16.0/1.0.1"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)

        old_mod = b"old-mod"
        sha256_o, sha512_o, sha1_o = _hashes(old_mod)
        upgrade_env.cas.put_bytes(old_mod)
        lf = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/legacy.jar",
                    sha256=sha256_o,
                    size=len(old_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=sha512_o,
                    sha1=sha1_o,
                    project_id="legacy",
                    version_id="v1",
                ),
            ),
            lec=LecRef(key=lec_old),
        )
        GitRepositoryService(upgrade_env.layout).initialize(server_id, server_root, lf)
        GitBranchService(upgrade_env.layout).create_branch(
            server_id, server_root, "upgrade-1.21.4", start_point="main"
        )

        async def download_fabric(
            url: str, cas: ArtifactCas, **_kwargs: Any
        ) -> VerifiedDownloadResult:
            assert url == "https://meta.fabricmc.net/v2/versions/loader/1.21.4/0.16.0/1.0.1/server/jar"
            payload = b"fabric server launcher"
            sha256, sha512, sha1 = _hashes(payload)
            cas.put_bytes(payload)
            return VerifiedDownloadResult(sha256, sha512, sha1, len(payload), url, 0)

        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
            upgrade_repo=SQLServerUpgradeRepository(upgrade_env.async_factory),
            download_to_cas=download_fabric,
        )
        upgrade, matrix = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="fabric", version="0.16.0"),
            mode="advanced",
            server_root=server_root,
            target_lec_key=lec_new,
            keep_paths=["mods/legacy.jar"],
        )
        assert not matrix.has_blockers

        prepared = await svc.prepare_advanced_upgrade_branch(
            str(upgrade.id), server_root=server_root
        )
        assert prepared.upgrade_branch is not None
        assert "/" not in prepared.upgrade_branch
        assert prepared.upgrade_branch.startswith("upgrade-1.21.4-")
        assert len(prepared.upgrade_branch) <= 63

        async with upgrade_env.async_factory() as session:
            row = (
                await session.execute(
                    select(ServerBranchModel).where(
                        ServerBranchModel.server_id == server_id,
                        ServerBranchModel.name == prepared.upgrade_branch,
                    )
                )
            ).scalar_one_or_none()
            assert row is not None
            assert row.head_commit_id == prepared.target_main_sha

    @pytest.mark.asyncio
    async def test_short_prefixed_server_dir_swap_validation_and_simple_upgrade(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "5a206ead96d94c388ee4be3c246237aa"
        server_root = upgrade_env.servers_root / "server-5a206ead"
        server_root.mkdir(parents=True)
        (server_root / "world").mkdir()
        (server_root / "world" / "data.txt").write_text("simple-world-v1", encoding="utf-8")
        (server_root / "plugins").mkdir()
        await _seed_orch_server(server_id, "simple", server_root)

        staging_dir = upgrade_env.servers_root / "server-5a206ead.staging"
        prev_dir = upgrade_env.servers_root / "server-5a206ead.prev"
        other_prev = upgrade_env.servers_root / "server-deadbeef.prev"

        reconciler = RefreshStartupReconciler(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            servers_data_dir=upgrade_env.servers_root,
        )
        assert reconciler.validate_swap_path(server_id, prev_dir, field="previous_path") == prev_dir
        assert (
            reconciler.validate_swap_path(
                server_id, prev_dir, field="previous_path", live_root=server_root
            )
            == prev_dir
        )
        assert (
            reconciler.validate_swap_path(
                server_id, staging_dir, field="staging_path", live_root=server_root
            )
            == staging_dir
        )
        with pytest.raises(ValidationError, match="does not belong to server"):
            reconciler.validate_swap_path(server_id, other_prev, field="previous_path")
        with pytest.raises(ValidationError, match="does not belong to server"):
            reconciler.validate_swap_path(
                server_id, other_prev, field="previous_path", live_root=server_root
            )

        lec_old, lec_new = "paper/1.21.1/100", "paper/1.21.4/200"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)
        LockfileService(upgrade_env.layout).write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.21.1",
                loader=LoaderRef(id="paper", version="100"),
                base_overrides={},
                lec=LecRef(key=lec_old),
                files=(),
            ),
        )
        prev_dir.mkdir(parents=True)
        (prev_dir / "old-marker.txt").write_text("stale", encoding="utf-8")
        stale_journal = await upgrade_env.journal_repo.create(
            server_id=server_id,
            fencing_token=1,
            live_path=server_root,
            staging_path=staging_dir,
            previous_path=prev_dir,
            phase="ROLLING_BACK",
            retention_policy="until_confirm",
            previous_tree_retained=True,
        )
        assert stale_journal.phase == "ROLLING_BACK"

        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
        )
        upgrade, matrix = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="paper", version="200"),
            mode="simple",
            target_lec_key=lec_new,
            ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
        )
        assert not matrix.has_blockers

        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=_FakeBackupService(),
            runtime=_FakeRuntime(),
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
            live_root=server_root,
        )
        res = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
        )
        assert res.rolled_back is False
        confirmed = await svc.confirm_upgrade_and_unpin(
            str(upgrade.id), refresh_service=refresh_svc
        )
        assert str(confirmed.status) == "confirmed"
        assert not prev_dir.exists()

    @pytest.mark.asyncio
    async def test_unlinked_until_confirm_journal_is_auto_confirmed_on_new_upgrade(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "server-orphan-prev"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        (server_root / "world").mkdir()
        (server_root / "world" / "data.txt").write_text("world-v1", encoding="utf-8")
        (server_root / "plugins").mkdir()
        await _seed_orch_server(server_id, "simple", server_root)

        staging_dir = upgrade_env.servers_root / f"{server_id}.staging"
        prev_dir = upgrade_env.servers_root / f"{server_id}.prev"
        prev_dir.mkdir(parents=True)
        (prev_dir / "legacy.txt").write_text("prior recovery data", encoding="utf-8")

        prior = await upgrade_env.journal_repo.create(
            server_id=server_id,
            fencing_token=1,
            live_path=server_root,
            staging_path=staging_dir,
            previous_path=prev_dir,
            phase="QUIESCED",
            retention_policy="until_confirm",
            previous_tree_retained=True,
        )
        await upgrade_env.journal_repo.transition(
            prior.journal_id,
            fencing_token=1,
            phase="COMPLETED",
            previous_tree_retained=True,
            retention_policy="until_confirm",
        )

        lec_old, lec_new = "paper/1.21.1/100", "paper/1.21.4/200"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)
        LockfileService(upgrade_env.layout).write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.21.1",
                loader=LoaderRef(id="paper", version="100"),
                base_overrides={},
                lec=LecRef(key=lec_old),
                files=(),
            ),
        )
        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
        )
        upgrade, matrix = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="paper", version="200"),
            mode="simple",
            target_lec_key=lec_new,
            ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
        )
        assert not matrix.has_blockers

        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=_FakeBackupService(),
            runtime=_FakeRuntime(),
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
            live_root=server_root,
        )
        res = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
        )
        assert res.rolled_back is False
        assert not (prev_dir / "legacy.txt").exists()
        confirmed = await upgrade_env.journal_repo.get(prior.journal_id)
        assert confirmed is not None and confirmed.phase == "UPGRADE_CONFIRMED"
        assert not confirmed.previous_tree_retained

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("offline_addon_catalog")
    async def test_simple_purpur_upgrade_replaces_server_jar_and_excludes_superseded_plugins(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        server_id = "server-purpur-upg"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        (server_root / "world").mkdir()
        (server_root / "world" / "level.dat").write_bytes(b"world-data")
        (server_root / "server.properties").write_text("enable-rcon=false\n", encoding="utf-8")
        (server_root / "plugins" / ".paper-remapped").mkdir(parents=True)
        (server_root / "plugins" / ".paper-remapped" / "old.jar").write_bytes(b"old-remap")
        (server_root / "versions" / "1.21.4").mkdir(parents=True)
        (server_root / "versions" / "1.21.4" / "purpur-1.21.4.jar").write_bytes(b"old-patched")

        old_server_jar = b"old-purpur-1.21.4-server-jar"
        old_plugin_bytes = b"old-veinminer-2.6.0"
        new_server_jar = b"NEW-PURPUR-1.21.11-SERVER-JAR"
        new_plugin_bytes = b"NEW-VEINMINER-2.7.0"
        (server_root / "server.jar").write_bytes(old_server_jar)
        (server_root / "plugins" / "veinminer-paper-2.6.0.jar").write_bytes(old_plugin_bytes)
        await _seed_orch_server(server_id, "simple", server_root)

        old_srv_sha256, _, _ = _hashes(old_server_jar)
        old_plug_256, old_plug_512, old_plug_1 = _hashes(old_plugin_bytes)
        _, new_plug_512, new_plug_1 = _hashes(new_plugin_bytes)
        upgrade_env.cas.put_bytes(old_server_jar)
        upgrade_env.cas.put_bytes(old_plugin_bytes)

        lec_old, lec_new = "purpur/1.21.4/latest", "purpur/1.21.11/2568"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)
        LockfileService(upgrade_env.layout).write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.21.4",
                loader=LoaderRef(id="purpur", version="latest"),
                base_overrides={},
                lec=LecRef(key=lec_old),
                files=(
                    LockfileFile(
                        path="plugins/veinminer-paper-2.6.0.jar",
                        sha256=old_plug_256,
                        size=len(old_plugin_bytes),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.USER,
                        sha512=old_plug_512,
                        sha1=old_plug_1,
                    ),
                    LockfileFile(
                        path="server.jar",
                        sha256=old_srv_sha256,
                        size=len(old_server_jar),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.USER,
                    ),
                ),
            ),
        )
        identified = _ver(
            "ver-260",
            "proj-vein",
            filename="veinminer-paper-2.6.0.jar",
            url="https://cdn.modrinth.com/data/proj-vein/versions/ver-260/veinminer-paper-2.6.0.jar",
            sha512=old_plug_512,
            sha1=old_plug_1,
            game_versions=("1.21.4",),
            loaders=("purpur", "paper"),
        )
        target_rec = _ver(
            "ver-270",
            "proj-vein",
            filename="veinminer-paper-2.7.0.jar",
            url="https://cdn.modrinth.com/data/proj-vein/versions/ver-270/veinminer-paper-2.7.0.jar",
            sha512=new_plug_512,
            sha1=new_plug_1,
            game_versions=("1.21.11",),
            loaders=("purpur", "paper"),
        )

        async def fake_download_to_cas(
            url: str, target_cas: ArtifactCas, **_kwargs: Any
        ) -> VerifiedDownloadResult:
            payload = new_server_jar if "purpurmc.org" in url else new_plugin_bytes
            sha256, sha512, sha1 = _hashes(payload)
            target_cas.put_bytes(payload)
            return VerifiedDownloadResult(
                final_url=url,
                redirect_count=0,
                sha256=sha256,
                sha512=sha512,
                sha1=sha1,
                size=len(payload),
            )

        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(
                version_files={old_plug_512: identified}, updates={old_plug_512: target_rec}
            ),  # type: ignore[arg-type]
            download_to_cas=fake_download_to_cas,
        )
        with patch(
            "app.modules.versioning.application.modpack_upgrade_service._resolve_purpur_latest_build",
            new=AsyncMock(return_value="2568"),
        ):
            upgrade, matrix = await svc.plan_upgrade(
                server_id,
                target_mc="1.21.11",
                target_loader=LoaderRef(id="purpur", version="latest"),
                mode="simple",
                ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
            )
        assert str(upgrade.target_lec_key) == lec_new
        assert not matrix.has_blockers

        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=_FakeBackupService(),
            runtime=_FakeRuntime(),
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
            live_root=server_root,
        )
        stages_seen: list[str] = []

        async def _record_stage(stage: str) -> None:
            stages_seen.append(stage)

        res = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
            on_stage=_record_stage,
        )
        assert res.rolled_back is False
        assert stages_seen == [
            "BACKUP_AND_MERGE", "STAGE_FILES", "SWAP_LIVE_TREE", "HEALTH_GATE", "FINALIZE"
        ]
        assert (server_root / "server.jar").read_bytes() == new_server_jar
        assert (server_root / "plugins" / "veinminer-paper-2.7.0.jar").read_bytes() == (
            new_plugin_bytes
        )
        assert not (server_root / "plugins" / "veinminer-paper-2.6.0.jar").exists()
        assert not (server_root / "plugins" / ".paper-remapped").exists()
        assert not (server_root / "versions" / "1.21.4").exists()
        assert (server_root / "world" / "level.dat").read_bytes() == b"world-data"

    @pytest.mark.asyncio
    async def test_simple_upgrade_enforces_class_d_rcon_even_if_disk_had_false(
        self, upgrade_env: _UpgradeEnv
    ) -> None:
        """execute_simple_upgrade must force enable-rcon=true and non-empty rcon.password."""
        server_id = "server-rcon-upgrade"
        server_root = upgrade_env.servers_root / server_id
        server_root.mkdir(parents=True)
        await _seed_orch_server(server_id, "simple", server_root)
        (server_root / "server.jar").write_bytes(b"old-jar")
        (server_root / "server.properties").write_text(
            "server-port=25565\nenable-rcon=false\nrcon.port=25581\nrcon.password=\n",
            encoding="utf-8",
        )

        lec_old = "paper/1.21.1/100"
        lec_new = "paper/1.21.4/200"
        await _seed_ready_lec(upgrade_env, lec_old)
        await _seed_ready_lec(upgrade_env, lec_new)

        LockfileService(upgrade_env.layout).write(
            server_id,
            LockfileV21(
                format=2,
                mc="1.21.1",
                loader=LoaderRef(id="paper", version="100"),
                base_overrides={},
                lec=LecRef(key=lec_old),
                files=(),
            ),
        )

        svc = ModpackUpgradeService(
            upgrade_env.layout,
            upgrade_env.async_factory,
            modrinth_client=_FakeModrinth(version_files={}, updates={}),  # type: ignore[arg-type]
        )
        upgrade, matrix = await svc.plan_upgrade(
            server_id,
            target_mc="1.21.4",
            target_loader=LoaderRef(id="paper", version="200"),
            mode="simple",
            target_lec_key=lec_new,
            ensure_baseline_fn=lambda _sid: asyncio.sleep(0),
        )
        assert not matrix.has_blockers

        refresh_svc = LiveRefreshService(
            upgrade_env.layout,
            repository=upgrade_env.journal_repo,
            backup_service=_FakeBackupService(),
            runtime=_FakeRuntime(),
            repo_lease=upgrade_env.repo_lease,
            servers_data_dir=upgrade_env.servers_root,
            live_root=server_root,
        )

        res = await svc.execute_simple_upgrade(
            str(upgrade.id),
            server_root=server_root,
            refresh_service=refresh_svc,
            health_gate=_FakeHealthGate(passed=True),  # type: ignore[arg-type]
        )
        assert res.rolled_back is False

        props_text = (server_root / "server.properties").read_text(encoding="utf-8")
        props_map = {}
        for line in props_text.splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                props_map[k.strip()] = v.strip()
        assert props_map.get("enable-rcon") == "true"
        assert props_map.get("rcon.port") == "25581"
        assert len(props_map.get("rcon.password", "")) == 32


# ===========================================================================
# 8. Modpack & Upgrade REST API, RBAC, Settings, LEC & Background Operations
# ===========================================================================


@_POSIX_ONLY
class TestModpackUpgradeApi:
    @pytest.mark.asyncio
    async def test_curseforge_integration_key_lifecycle_and_secret_hygiene(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        res = await api.client.get("/api/v1/settings/integrations/curseforge", headers=api.headers)
        assert res.status_code == 200, res.text
        assert res.json() == {"configured": False, "source": "none", "hint": None}

        for bad_body in (
            {"api_key": CF_SECRET_KEY, "unexpected": True},
            {"api_key": "abc\ndef"},
            {"api_key": "   "},
        ):
            r = await api.client.put(
                "/api/v1/settings/integrations/curseforge", json=bad_body, headers=api.headers
            )
            assert r.status_code == 422

        put_res = await api.client.put(
            "/api/v1/settings/integrations/curseforge",
            json={"api_key": CF_SECRET_KEY},
            headers=api.headers,
        )
        assert put_res.status_code == 200, put_res.text
        assert put_res.json() == {"configured": True, "source": "panel", "hint": "***...9876"}
        assert CF_SECRET_KEY not in put_res.text

        get_res = await api.client.get(
            "/api/v1/settings/integrations/curseforge", headers=api.headers
        )
        assert get_res.status_code == 200
        assert get_res.json() == {"configured": True, "source": "panel", "hint": "***...9876"}
        assert CF_SECRET_KEY not in get_res.text

        async with database.session_factory() as session:
            row = await session.get(PanelIntegrationSecretModel, "curseforge_api_key")
            assert row is not None
            row_any = cast(Any, row)
            assert CF_SECRET_KEY.encode("utf-8") not in bytes(row_any.ciphertext)
            assert row_any.key_hint == "***...9876"

        del_res = await api.client.delete(
            "/api/v1/settings/integrations/curseforge", headers=api.headers
        )
        assert del_res.status_code == 200
        assert del_res.json() == {"configured": False, "source": "none", "hint": None}

    @pytest.mark.asyncio
    async def test_mrpack_inspect_and_install_simple_and_advanced_modes(self, p55_api: Any) -> None:
        api = p55_api
        mod_bytes = b"modrinth-server-jar-bytes"
        _, mod_sha512, mod_sha1 = _hashes(mod_bytes)
        mod_url = "https://cdn.modrinth.com/data/modA/versions/1.0/modA.jar"
        api.download_map[mod_url] = mod_bytes

        client_mod_bytes = b"client-only-jar"
        _, cm_sha512, cm_sha1 = _hashes(client_mod_bytes)

        mrpack = _make_mrpack_bytes(
            mc_version="1.20.4",
            loader_key="fabric-loader",
            loader_version="0.16.0",
            files=[
                {
                    "path": "mods/server-mod.jar",
                    "hashes": {"sha1": mod_sha1, "sha512": mod_sha512},
                    "fileSize": len(mod_bytes),
                    "downloads": [mod_url],
                    "env": {"server": "required", "client": "required"},
                },
                {
                    "path": "mods/client-only.jar",
                    "hashes": {"sha1": cm_sha1, "sha512": cm_sha512},
                    "fileSize": len(client_mod_bytes),
                    "downloads": ["https://cdn.modrinth.com/data/client/1.0/client.jar"],
                    "env": {"server": "unsupported", "client": "required"},
                },
            ],
            overrides={"config/pack.toml": b"enabled = true\n"},
            client_overrides={"config/client-only.toml": b"client = true\n"},
        )
        await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")

        # 1. Inspect Simple mode
        inspect_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert inspect_res.status_code == 200, inspect_res.text
        inspected = inspect_res.json()
        assert inspected["has_unresolved_blockers"] is False
        assert [f["path"] for f in inspected["plan"]["files"]] == ["mods/server-mod.jar"]
        assert inspected["plan"]["skipped_client_files"] == ["mods/client-only.jar"]
        assert "ignored_override_layer:client-overrides" in inspected["plan"]["warnings"]
        assert not (api.simple_root / "config" / "pack.toml").exists()
        assert not (api.simple_root / "mods" / "server-mod.jar").exists()

        # 2. Install Simple mode (sync)
        install_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": inspected["staged_pack_id"]},
            headers=api.headers,
        )
        assert install_res.status_code == 200, install_res.text
        inst = install_res.json()
        assert inst["status"] == "confirmed"
        assert inst["files_installed"] == 1
        assert inst["base_overrides_count"] == 1
        assert inst["lec_key"] == "fabric/1.20.4/0.16.0/1.0.1"
        assert (api.simple_root / "config" / "pack.toml").read_bytes() == b"enabled = true\n"
        assert (api.simple_root / "mods" / "server-mod.jar").read_bytes() == mod_bytes
        host_lf = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
        assert host_lf is not None and host_lf.mc == "1.20.4"
        assert host_lf.lec is not None and host_lf.lec.key == "fabric/1.20.4/0.16.0/1.0.1"

        # 3. Inspect + Install Advanced mode (async_mode=True -> 202 -> COMPLETED)
        adv_inspect = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert adv_inspect.status_code == 200, adv_inspect.text
        adv_install = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": adv_inspect.json()["staged_pack_id"], "async_mode": True},
            headers=api.headers,
        )
        assert adv_install.status_code == 202, adv_install.text
        op_id = adv_install.json()["operation_id"]
        assert op_id is not None
        assert str((await _wait_for_operation(op_id)).status) == "COMPLETED"

        main_wt = api.adv_root / ".onx" / "worktrees" / "main"
        assert (main_wt / "onx-jars.lock.json").is_file()
        committed_lf = parse_lockfile((main_wt / "onx-jars.lock.json").read_bytes())
        assert committed_lf.mc == "1.20.4"
        assert "config/pack.toml" in committed_lf.base_overrides

    @pytest.mark.asyncio
    async def test_advanced_branch_scoped_modpack_install_idempotent_server_jar_and_main_protection(
        self, p55_api: Any
    ) -> None:
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
        from app.modules.versioning.infrastructure.models import ServerBranchModel

        api = p55_api
        cas = ArtifactCas(api.layout.cas)
        server_jar_bytes = b"PK\x03\x04fabric-launcher-1.20.4"
        server_jar_sha256 = cas.put_bytes(server_jar_bytes)
        _, server_jar_sha512, server_jar_sha1 = _hashes(server_jar_bytes)

        # Initialize Git repo with initial lockfile containing matching 1.20.4/fabric server.jar
        seed_lf = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="server.jar",
                    sha256=server_jar_sha256,
                    size=len(server_jar_bytes),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                    sha512=server_jar_sha512,
                    sha1=server_jar_sha1,
                ),
            ),
        )
        GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, seed_lf)

        branch_svc = GitBranchService(api.layout)
        main_before = branch_svc.get_branch(ADV_SERVER_ID, api.adv_root, "main")
        assert main_before is not None
        add_modback_info = branch_svc.create_branch(
            ADV_SERVER_ID, api.adv_root, "add_modback", start_point="main"
        )
        assert add_modback_info.worktree_path is not None

        # Protect main branch in SQLite and record initial server MC/loader
        async with database.session_factory() as session:
            srv_before = await session.get(ServerModel, ADV_SERVER_ID)
            assert srv_before is not None
            orig_mc = str(srv_before.minecraft_version)
            orig_loader = str(srv_before.server_type)
            session.add(
                ServerBranchModel(
                    id="br-main-protected",
                    server_id=ADV_SERVER_ID,
                    name="main",
                    is_protected=True,
                    protection_policy={
                        "allow_direct_commit": False,
                        "require_test_pass": True,
                    },
                )
            )
            await session.commit()

        mod_bytes = b"branch-modpack-jar-bytes"
        _, mod_sha512, mod_sha1 = _hashes(mod_bytes)
        mod_url = "https://cdn.modrinth.com/data/branchmod/versions/1.0/branchmod.jar"
        api.download_map[mod_url] = mod_bytes
        mrpack = _make_mrpack_bytes(
            mc_version="1.20.4",
            loader_key="fabric-loader",
            loader_version="0.16.0",
            files=[
                {
                    "path": "mods/branch-mod.jar",
                    "hashes": {"sha1": mod_sha1, "sha512": mod_sha512},
                    "fileSize": len(mod_bytes),
                    "downloads": [mod_url],
                    "env": {"server": "required", "client": "required"},
                },
            ],
            overrides={"config/branch-pack.toml": b"branch_only = true\n"},
        )
        await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")

        # 1. Explicit branch="main" must be rejected when main is protected
        insp_main = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert insp_main.status_code == 200, insp_main.text
        blocked = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": insp_main.json()["staged_pack_id"], "branch": "main"},
            headers=api.headers,
        )
        assert blocked.status_code in (403, 409), blocked.text

        # 2. Install onto working branch "add_modback"
        insp_br = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert insp_br.status_code == 200, insp_br.text
        inst_br = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={
                "staged_pack_id": insp_br.json()["staged_pack_id"],
                "branch": "add_modback",
            },
            headers=api.headers,
        )
        assert inst_br.status_code == 200, inst_br.text
        body = inst_br.json()
        assert body["status"] == "confirmed"
        assert body["commit_sha"]

        # Verify add_modback has the modpack + preserved server.jar
        br_after = branch_svc.get_branch(ADV_SERVER_ID, api.adv_root, "add_modback")
        assert br_after is not None and br_after.worktree_path is not None
        assert (br_after.worktree_path / "config" / "branch-pack.toml").read_bytes() == (
            b"branch_only = true\n"
        )
        br_lf = parse_lockfile((br_after.worktree_path / "onx-jars.lock.json").read_bytes())
        br_paths = {f.path for f in br_lf.files}
        assert "mods/branch-mod.jar" in br_paths
        assert "server.jar" in br_paths

        # Verify main, live server_root, and SQLite servers row were NOT mutated
        main_after = branch_svc.get_branch(ADV_SERVER_ID, api.adv_root, "main")
        assert main_after is not None and main_after.sha == main_before.sha
        assert not (api.adv_root / "config" / "branch-pack.toml").exists()
        assert not (api.adv_root / "mods" / "branch-mod.jar").exists()
        async with database.session_factory() as session:
            srv_after = await session.get(ServerModel, ADV_SERVER_ID)
            assert srv_after is not None
            assert str(srv_after.minecraft_version) == orig_mc
            assert str(srv_after.server_type) == orig_loader

        # 3. Replaying the confirmed staged pack is rejected without another commit.
        retry_res = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={
                "staged_pack_id": insp_br.json()["staged_pack_id"],
                "branch": "add_modback",
            },
            headers=api.headers,
        )
        assert retry_res.status_code == 409, retry_res.text
        br_retry = branch_svc.get_branch(ADV_SERVER_ID, api.adv_root, "add_modback")
        assert br_retry is not None and br_retry.sha == br_after.sha

    @pytest.mark.asyncio
    async def test_live_root_modpack_install_overwrites_server_jar_and_clean_export_stays_strict(
        self, p55_api: Any, tmp_path: Path
    ) -> None:
        from app.core.allowlist import SymlinkEscapeError
        from app.modules.versioning.infrastructure.clean_export import CleanExportService
        from app.modules.versioning.infrastructure.git_repository import GitRepositoryService

        api = p55_api
        cas = ArtifactCas(api.layout.cas)
        old_jar = b"PK\x03\x04old-provisioned-fabric-server-jar"
        new_jar = b"PK\x03\x04new-modpack-fabric-0.16.14-server-jar"
        new_jar_sha256 = cas.put_bytes(new_jar)
        _, new_jar_sha512, new_jar_sha1 = _hashes(new_jar)

        # Pre-populate both Simple and Advanced live roots with older provisioned server.jar
        (api.simple_root / "server.jar").write_bytes(old_jar)
        (api.adv_root / "server.jar").write_bytes(old_jar)

        # Seed Advanced repo with initial lockfile pointing to old server.jar
        old_sha256 = cas.put_bytes(old_jar)
        _, old_sha512, old_sha1 = _hashes(old_jar)
        init_lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="1.21.1"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="server.jar",
                    sha256=old_sha256,
                    size=len(old_jar),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                    sha512=old_sha512,
                    sha1=old_sha1,
                ),
            ),
        )
        GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, init_lf)

        # Register the Fabric 0.16.14 launcher jar in the fake downloader map so
        # _resolve_server_jar_entry_for_modpack fetches new_jar deterministically.
        lec_key = "fabric/1.21.1/0.16.14/1.0.1"
        await api.lec_builder.ensure_lec(lec_key)
        for base in ("https://meta.fabricmc.net", "https://meta2.fabricmc.net", "https://meta3.fabricmc.net"):
            for inst_ver in ("1.0.1", "1.1.0", "1.1.1", "1.1.2"):
                api.download_map[
                    f"{base}/v2/versions/loader/1.21.1/0.16.14/{inst_ver}/server/jar"
                ] = new_jar

        mod_bytes = b"modpack-server-mod-bytes"
        _, mod_sha512, mod_sha1 = _hashes(mod_bytes)
        mod_url = "https://cdn.modrinth.com/data/overwrite/versions/1.0/overwrite.jar"
        api.download_map[mod_url] = mod_bytes
        mrpack = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/overwrite-mod.jar",
                    "hashes": {"sha1": mod_sha1, "sha512": mod_sha512},
                    "fileSize": len(mod_bytes),
                    "downloads": [mod_url],
                    "env": {"server": "required", "client": "required"},
                },
            ],
            overrides={"config/overwrite.toml": b"ok = true\n"},
        )

        # 1. Simple mode: overwrites older server_root/server.jar cleanly
        s_insp = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert s_insp.status_code == 200, s_insp.text
        s_inst = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": s_insp.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert s_inst.status_code == 200, s_inst.text
        assert (api.simple_root / "server.jar").read_bytes() == new_jar

        # 2. Create-Server Advanced mode (branch=None): overwrites older server.jar cleanly
        a_insp = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert a_insp.status_code == 200, a_insp.text
        a_inst = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": a_insp.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert a_inst.status_code == 200, a_inst.text
        assert (api.adv_root / "server.jar").read_bytes() == new_jar

        # 3. CleanExportService._materialize_class_a default (overwrite=False) stays strict
        ce = CleanExportService(api.layout, cas=cas)
        strict_dest = tmp_path / "strict-export"
        strict_dest.mkdir(parents=True)
        (strict_dest / "server.jar").write_bytes(old_jar)
        target_lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.14"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="server.jar",
                    sha256=new_jar_sha256,
                    size=len(new_jar),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.USER,
                    sha512=new_jar_sha512,
                    sha1=new_jar_sha1,
                ),
            ),
        )
        with pytest.raises(ConflictError, match="Export path collides with a Class-A CAS entry"):
            ce._materialize_class_a(strict_dest, target_lf)

        # 4. overwrite=True STILL rejects symlinks unconditionally
        sym_dest = tmp_path / "symlink-export"
        sym_dest.mkdir(parents=True)
        outside = tmp_path / "outside.jar"
        outside.write_bytes(old_jar)
        (sym_dest / "server.jar").symlink_to(outside)
        with pytest.raises(SymlinkEscapeError):
            ce._materialize_class_a(sym_dest, target_lf, overwrite=True)
        assert outside.read_bytes() == old_jar

    @pytest.mark.asyncio
    async def test_simple_mode_modpack_b_over_modpack_a_cleans_jars_and_configs_preserves_world(
        self, p55_api: Any
    ) -> None:
        from sqlalchemy import select as _select

        from app.core.persistence.db import database as _db
        from app.modules.plugin.infrastructure.models import PluginModel

        api = p55_api
        mod_a_bytes = b"PK\x03\x04mod-a-bytes-v1"
        mod_b_bytes = b"PK\x03\x04mod-b-bytes-v2"
        _, a_sha512, a_sha1 = _hashes(mod_a_bytes)
        _, b_sha512, b_sha1 = _hashes(mod_b_bytes)
        url_a = "https://cdn.modrinth.com/data/moda/versions/1.0/mod-a.jar"
        url_b = "https://cdn.modrinth.com/data/modb/versions/2.0/mod-b.jar"
        api.download_map[url_a] = mod_a_bytes
        api.download_map[url_b] = mod_b_bytes

        pack_a = _make_mrpack_bytes(
            mc_version="1.20.4",
            loader_key="fabric-loader",
            loader_version="0.16.10",
            files=[
                {
                    "path": "mods/mod-a.jar",
                    "hashes": {"sha1": a_sha1, "sha512": a_sha512},
                    "fileSize": len(mod_a_bytes),
                    "downloads": [url_a],
                    "env": {"server": "required", "client": "required"},
                }
            ],
            overrides={"config/mod-a.toml": b"enabled = true\n"},
        )
        pack_b = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/mod-b.jar",
                    "hashes": {"sha1": b_sha1, "sha512": b_sha512},
                    "fileSize": len(mod_b_bytes),
                    "downloads": [url_b],
                    "env": {"server": "required", "client": "required"},
                }
            ],
            overrides={"config/mod-b.toml": b"mode = 'b'\n"},
        )

        # Fresh server inspect should emit no replacement/version/world warnings
        insp_a = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack-a.mrpack", pack_a, "application/zip")},
            headers=api.headers,
        )
        assert insp_a.status_code == 200, insp_a.text
        warnings_a = insp_a.json()["plan"]["warnings"]
        assert not any(w.startswith("existing_modpack_will_be_replaced:") for w in warnings_a)
        assert not any(w.startswith("mc_loader_version_change:") for w in warnings_a)
        assert "existing_world_backup_recommended" not in warnings_a

        inst_a = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": insp_a.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert inst_a.status_code == 200, inst_a.text
        assert (api.simple_root / "mods" / "mod-a.jar").is_file()
        assert (api.simple_root / "config" / "mod-a.toml").is_file()

        # Seed existing world/ and Class-C ops.json
        (api.simple_root / "world").mkdir(parents=True, exist_ok=True)
        (api.simple_root / "world" / "level.dat").write_bytes(b"precious-world-data")
        (api.simple_root / "ops.json").write_text("[]\n", encoding="utf-8")

        # Inspect Modpack B over Modpack A -> must emit all 3 structured warnings
        insp_b = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack-b.mrpack", pack_b, "application/zip")},
            headers=api.headers,
        )
        assert insp_b.status_code == 200, insp_b.text
        warnings_b = insp_b.json()["plan"]["warnings"]
        assert any(
            w.startswith("existing_modpack_will_be_replaced:") for w in warnings_b
        ), warnings_b
        assert any(
            w == "mc_loader_version_change:fabric 1.20.4 -> fabric 1.21.1" for w in warnings_b
        ), warnings_b
        assert "existing_world_backup_recommended" in warnings_b

        # Install Modpack B -> old mod-a.jar and config/mod-a.toml must be removed
        inst_b = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": insp_b.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert inst_b.status_code == 200, inst_b.text
        assert not (api.simple_root / "mods" / "mod-a.jar").exists()
        assert not (api.simple_root / "config" / "mod-a.toml").exists()
        assert (api.simple_root / "mods" / "mod-b.jar").is_file()
        assert (api.simple_root / "config" / "mod-b.toml").is_file()
        assert (api.simple_root / "world" / "level.dat").read_bytes() == b"precious-world-data"
        assert (api.simple_root / "ops.json").read_text(encoding="utf-8") == "[]\n"

        # SQLite plugins table must contain only mod-b.jar
        async with _db.session_factory() as session:
            rows = (
                await session.execute(
                    _select(PluginModel).where(PluginModel.server_id == SIMPLE_SERVER_ID)
                )
            ).scalars().all()
            filenames = {r.filename for r in rows}
            assert "mod-b.jar" in filenames
            assert "mod-a.jar" not in filenames

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("offline_addon_catalog")
    async def test_advanced_mode_modpack_b_over_modpack_a_prunes_branch_and_live_refresh(
        self, p55_api: Any
    ) -> None:
        from app.api.v1.routers import versioning as versioning_router
        from app.api.v1.schemas.versioning import RefreshServerHttpRequest
        from app.modules.versioning.application.refresh_orchestrator import (
            HealthGateResult,
            LiveRefreshService,
        )
        from app.modules.versioning.application.repo_lease import RepoLeaseManager
        from app.modules.versioning.infrastructure.class_c_snapshot import ClassCSnapshotService
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_merge import GitMergeService
        from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRepository
        from app.modules.versioning.infrastructure.runtime_adapters import CleanExportStageAdapter

        api = p55_api
        mod_a_bytes = b"PK\x03\x04adv-mod-a-bytes"
        mod_b_bytes = b"PK\x03\x04adv-mod-b-bytes"
        _, a_sha512, a_sha1 = _hashes(mod_a_bytes)
        _, b_sha512, b_sha1 = _hashes(mod_b_bytes)
        url_a = "https://cdn.modrinth.com/data/advmoda/versions/1.0/mod-a.jar"
        url_b = "https://cdn.modrinth.com/data/advmodb/versions/2.0/mod-b.jar"
        api.download_map[url_a] = mod_a_bytes
        api.download_map[url_b] = mod_b_bytes

        pack_a = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.10",
            files=[
                {
                    "path": "mods/mod-a.jar",
                    "hashes": {"sha1": a_sha1, "sha512": a_sha512},
                    "fileSize": len(mod_a_bytes),
                    "downloads": [url_a],
                    "env": {"server": "required", "client": "required"},
                }
            ],
            overrides={"config/mod-a.toml": b"a = true\n"},
        )
        pack_b = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.10",
            files=[
                {
                    "path": "mods/mod-b.jar",
                    "hashes": {"sha1": b_sha1, "sha512": b_sha512},
                    "fileSize": len(mod_b_bytes),
                    "downloads": [url_b],
                    "env": {"server": "required", "client": "required"},
                }
            ],
            overrides={"config/mod-b.toml": b"b = true\n"},
        )

        # 1. Install Modpack A onto Advanced server (initializes Git main + live root)
        insp_a = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack-a.mrpack", pack_a, "application/zip")},
            headers=api.headers,
        )
        assert insp_a.status_code == 200, insp_a.text
        inst_a = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": insp_a.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert inst_a.status_code == 200, inst_a.text
        assert (api.adv_root / "mods" / "mod-a.jar").is_file()
        assert (api.adv_root / "config" / "mod-a.toml").is_file()

        # Seed world/level.dat in live root
        (api.adv_root / "world").mkdir(parents=True, exist_ok=True)
        (api.adv_root / "world" / "level.dat").write_bytes(b"adv-world-state")

        # 2. Create working branch and install Modpack B onto it
        branch_svc = GitBranchService(api.layout)
        br = branch_svc.create_branch(
            ADV_SERVER_ID, api.adv_root, "modpack-b-test", start_point="main"
        )
        assert br.worktree_path is not None

        insp_b = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack-b.mrpack", pack_b, "application/zip")},
            headers=api.headers,
        )
        assert insp_b.status_code == 200, insp_b.text
        inst_b = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={
                "staged_pack_id": insp_b.json()["staged_pack_id"],
                "branch": "modpack-b-test",
            },
            headers=api.headers,
        )
        assert inst_b.status_code == 200, inst_b.text

        # Assert config/mod-a.toml was deleted from the branch worktree & Git tree
        assert not (br.worktree_path / "config" / "mod-a.toml").exists()
        assert (br.worktree_path / "config" / "mod-b.toml").is_file()
        runner = branch_svc.open_runner(ADV_SERVER_ID, api.adv_root)
        tree_files = set(
            runner.run("ls-tree", "-r", "--name-only", "modpack-b-test").stdout.splitlines()
        )
        assert "config/mod-a.toml" not in tree_files
        assert "config/mod-b.toml" in tree_files

        # 3. Merge working branch into main
        main_before = branch_svc.get_branch(ADV_SERVER_ID, api.adv_root, "main")
        assert main_before is not None
        merge_res = GitMergeService(api.layout).merge(
            ADV_SERVER_ID,
            api.adv_root,
            "main",
            [main_before.sha, "modpack-b-test"],
            "Merge Modpack B",
            environment_choice="source",
        )
        assert merge_res.commit_id

        # 4. Invoke post_refresh and verify LiveRefreshRequest receives both lockfiles
        # and LiveRefreshService drops mods/mod-a.jar while preserving world/level.dat
        captured_requests: list[LiveRefreshRequest] = []

        class _FakeRuntime:
            def runtime_liveness(self) -> RuntimeLiveness:
                return RuntimeLiveness(RuntimeState.STOPPED)

            def stop(self, *, expected_identity: str | None = None) -> None:
                pass

            def start(self) -> bool:
                return True

        class _FakeBackup:
            async def create_pinned_backup(
                self, server_id: str, _live_dir: Path, *, operation_id: str
            ) -> VerifiedBackupReceipt:
                return VerifiedBackupReceipt(
                    backup_id=operation_id, server_id=server_id, operation_id=operation_id
                )

            async def restore_backup(
                self, _server_id: str, _backup_id: str, _live_dir: Path
            ) -> None:
                pass

            async def set_pinned(
                self, _server_id: str, _backup_id: str, _pinned: bool
            ) -> None:
                pass

        class _PassHealth:
            async def evaluate(self) -> HealthGateResult:
                return HealthGateResult(passed=True)

        class _CapturingBus:
            async def send(self, cmd: Any) -> Any:
                req: LiveRefreshRequest = cmd.request
                captured_requests.append(req)
                from app.core.command_bus import CommandResult
                from app.modules.server.application.lifecycle_lock import (
                    ServerLifecycleLeaseManager,
                )

                loop = asyncio.get_running_loop()
                stage_export = CleanExportStageAdapter(
                    api.layout,
                    server_id=ADV_SERVER_ID,
                    server_root=api.adv_root,
                    lockfile=req.target_lockfile,
                    loop=loop,
                    panel_properties={},
                    jvm_args="",
                    secrets={},
                )
                from app.core.persistence.db import database as _db

                refresh_svc = LiveRefreshService(
                    api.layout,
                    repository=RefreshJournalRepository(
                        api.layout, session_factory=_db.session_factory
                    ),
                    class_c_service=ClassCSnapshotService(
                        api.layout, session_factory=_db.session_factory
                    ),
                    repo_lease=RepoLeaseManager(locks_dir=api.layout.locks),
                    lifecycle_lease=ServerLifecycleLeaseManager(),
                    backup_service=_FakeBackup(),
                    runtime=_FakeRuntime(),
                    stage_export=stage_export,
                    live_root=api.adv_root,
                )
                result = await refresh_svc.refresh(req, health_gate=_PassHealth())
                return CommandResult(success=True, data=result)

        from app.modules.versioning.application.edit_preview import (
            EditSelection,
            preview_server_edit,
        )

        with patch(
            "app.core.host_state.resolve_host_state_layout",
            return_value=api.layout,
        ):
            preview = await preview_server_edit(api.layout, ADV_SERVER_ID, "deploy", None)
            selection = EditSelection(
                preview_id=preview.preview_id,
                choices={row.path: "saved" for row in preview.entries if row.action == "conflict"},
            )
            refresh_resp = await versioning_router.post_refresh(
                server_id=ADV_SERVER_ID,
                body=RefreshServerHttpRequest(edit_selection=selection),
                command_bus=_CapturingBus(),  # type: ignore[arg-type]
                _current_user={"id": "tester"},
            )
        assert refresh_resp.status == "ok"
        assert len(captured_requests) == 1
        assert captured_requests[0].deployed_lockfile is not None
        assert captured_requests[0].target_lockfile is not None

        # Live root after refresh: mod-a.jar is GONE, mod-b.jar is PRESENT, world/ preserved
        assert not (api.adv_root / "mods" / "mod-a.jar").exists()
        assert (api.adv_root / "mods" / "mod-b.jar").is_file()
        assert not (api.adv_root / "config" / "mod-a.toml").exists()
        assert (api.adv_root / "config" / "mod-b.toml").is_file()
        assert (api.adv_root / "world" / "level.dat").read_bytes() == b"adv-world-state"


    @pytest.mark.asyncio
    async def test_modpack_install_rows_excluded_from_active_upgrade_and_marked_failed_on_error(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        mod_bytes = b"modpack-banner-test-jar"
        _, mod_sha512, mod_sha1 = _hashes(mod_bytes)
        missing_url = "https://cdn.modrinth.com/data/banner/versions/1.0/missing.jar"
        mrpack = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/missing.jar",
                    "hashes": {"sha1": mod_sha1, "sha512": mod_sha512},
                    "fileSize": len(mod_bytes),
                    "downloads": [missing_url],
                    "env": {"server": "required", "client": "required"},
                },
            ],
        )

        # 1. Inspect/stage a modpack -> creates kind="modpack_install", status="planned"
        insp = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert insp.status_code == 200, insp.text
        staged_id = insp.json()["staged_pack_id"]

        # GET /upgrades must NOT treat a staged modpack_install as active_upgrade
        list_res = await api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades",
            headers=api.headers,
        )
        assert list_res.status_code == 200, list_res.text
        listed = list_res.json()
        assert listed["active_upgrade"] is None
        assert listed["banner_active"] is False

        # 2. Trigger an install failure in background mode (missing_url -> KeyError)
        fail_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": staged_id, "async_mode": True},
            headers=api.headers,
        )
        assert fail_res.status_code == 202, fail_res.text
        op = await _wait_for_operation(fail_res.json()["operation_id"])
        assert str(op.status) == "FAILED"

        # The modpack_install row must transition to status="failed" with error_message
        get_row = await api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{staged_id}",
            headers=api.headers,
        )
        assert get_row.status_code == 200, get_row.text
        row_json = get_row.json()
        assert row_json["kind"] == "modpack_install"
        assert row_json["status"] == "failed"
        assert row_json["error_message"]

        # GET /upgrades still reports active_upgrade=None and banner_active=False
        list_after_fail = await api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades",
            headers=api.headers,
        )
        assert list_after_fail.status_code == 200
        assert list_after_fail.json()["active_upgrade"] is None
        assert list_after_fail.json()["banner_active"] is False

        # 3. Genuine kind="server_upgrade" (status="planned") still surfaces as active_upgrade
        await api.upgrade_service._upgrade_repo.create(
            upgrade_id="upg-genuine-1",
            server_id=SIMPLE_SERVER_ID,
            kind="server_upgrade",
            mode="simple",
            status="planned",
            source_mc="1.21.1",
            target_mc="1.21.4",
            source_loader_id="fabric",
            target_loader_id="fabric",
            target_loader_version="0.16.14",
        )
        list_with_upgrade = await api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades",
            headers=api.headers,
        )
        assert list_with_upgrade.status_code == 200
        upg_payload = list_with_upgrade.json()
        assert upg_payload["active_upgrade"] is not None
        assert upg_payload["active_upgrade"]["id"] == "upg-genuine-1"
        assert upg_payload["active_upgrade"]["kind"] == "server_upgrade"

    @pytest.mark.asyncio
    async def test_mrpack_install_layer2_drops_client_only_jars_when_modrinth_unavailable(
        self, p55_api: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = p55_api

        def _jar(fmj: dict[str, Any]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("fabric.mod.json", json.dumps(fmj))
            return buf.getvalue()

        files_spec = []
        for fname, raw in (
            (
                "mods/lithium.jar",
                _jar({"id": "lithium", "name": "Lithium", "version": "1.0.0", "environment": "*"}),
            ),
            (
                "mods/sodium.jar",
                _jar(
                    {"id": "sodium", "name": "Sodium", "version": "0.6.0", "environment": "client"}
                ),
            ),
            (
                "mods/e4mc.jar",
                _jar({"id": "e4mc", "name": "e4mc", "version": "6.2.3", "environment": "*"}),
            ),
        ):
            _, sha512, sha1 = _hashes(raw)
            url = f"https://cdn.modrinth.com/data/{fname}/1.0/mod.jar"
            api.download_map[url] = raw
            files_spec.append(
                {
                    "path": fname,
                    "hashes": {"sha1": sha1, "sha512": sha512},
                    "fileSize": len(raw),
                    "downloads": [url],
                    "env": {"server": "required", "client": "required"},
                }
            )

        async def _failing_classify(_hashes_arg: list[str]) -> tuple:
            raise DownloadError("https://api.modrinth.com/v2/version_files", 503)

        monkeypatch.setattr(
            api.fake_modrinth, "classify_client_only_jars_by_sha512", _failing_classify
        )
        mrpack = _make_mrpack_bytes(files=files_spec)
        inspect_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("fo.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert inspect_res.status_code == 200, inspect_res.text
        inspected = inspect_res.json()
        assert "modrinth_client_check_unavailable" in inspected["plan"]["warnings"]
        assert len(inspected["plan"]["files"]) == 3

        install_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": inspected["staged_pack_id"]},
            headers=api.headers,
        )
        assert install_res.status_code == 200, install_res.text
        assert install_res.json()["files_installed"] == 1
        assert (api.simple_root / "mods" / "lithium.jar").is_file()
        assert not (api.simple_root / "mods" / "sodium.jar").exists()
        assert not (api.simple_root / "mods" / "e4mc.jar").exists()
        lf = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
        assert lf is not None and [f.path for f in lf.files] == ["mods/lithium.jar"]

    @pytest.mark.asyncio
    async def test_mrpack_rescues_fabric_hard_dependencies_tagged_server_unsupported(
        self, p55_api: Any
    ) -> None:
        api = p55_api

        def _jar(fmj: dict[str, Any]) -> bytes:
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("fabric.mod.json", json.dumps(fmj))
            return buf.getvalue()

        chipped_bytes = _jar(
            {
                "id": "chipped",
                "name": "Chipped",
                "version": "4.0.0",
                "environment": "*",
                "depends": {"athena": ">=4.0.0", "fabricloader": ">=0.15.0"},
            }
        )
        athena_bytes = _jar(
            {
                "id": "athena",
                "name": "Athena",
                "version": "4.0.1",
                "environment": "*",
                "depends": {"fusion": ">=1.1.0", "fabricloader": ">=0.15.0"},
            }
        )
        fusion_bytes = _jar(
            {
                "id": "fusion",
                "name": "Fusion",
                "version": "1.1.1",
                "environment": "*",
            }
        )
        sodium_bytes = _jar(
            {
                "id": "sodium",
                "name": "Sodium",
                "version": "0.6.0",
                "environment": "client",
            }
        )

        files_spec = []
        for fname, raw, server_env, register_download in (
            ("mods/chipped.jar", chipped_bytes, "required", True),
            ("mods/athena-fabric.jar", athena_bytes, "unsupported", True),
            ("mods/fusion-fabric.jar", fusion_bytes, "unsupported", True),
            # Deliberately NOT registered in api.download_map to prove true client-only
            # mods with no server dependents trigger zero network downloads.
            ("mods/sodium-fabric.jar", sodium_bytes, "unsupported", False),
        ):
            _, sha512, sha1 = _hashes(raw)
            url = f"https://cdn.modrinth.com/data/{Path(fname).stem}/1.0/{Path(fname).name}"
            if register_download:
                api.download_map[url] = raw
            files_spec.append(
                {
                    "path": fname,
                    "hashes": {"sha1": sha1, "sha512": sha512},
                    "fileSize": len(raw),
                    "downloads": [url],
                    "env": {"server": server_env, "client": "required"},
                }
            )

        mrpack = _make_mrpack_bytes(
            mc_version="1.20.4",
            loader_key="fabric-loader",
            loader_version="0.16.0",
            files=files_spec,
        )
        await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")

        # 1. Simple Mode: inspect + install
        simple_inspect = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("slimes.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert simple_inspect.status_code == 200, simple_inspect.text
        simple_staged = simple_inspect.json()
        assert [f["path"] for f in simple_staged["plan"]["files"]] == ["mods/chipped.jar"]
        assert set(simple_staged["plan"]["skipped_client_files"]) == {
            "mods/athena-fabric.jar",
            "mods/fusion-fabric.jar",
            "mods/sodium-fabric.jar",
        }

        simple_install = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": simple_staged["staged_pack_id"]},
            headers=api.headers,
        )
        assert simple_install.status_code == 200, simple_install.text
        assert simple_install.json()["status"] == "confirmed"
        assert (api.simple_root / "mods" / "chipped.jar").is_file()
        assert (api.simple_root / "mods" / "athena-fabric.jar").is_file()
        assert (api.simple_root / "mods" / "fusion-fabric.jar").is_file()
        assert not (api.simple_root / "mods" / "sodium-fabric.jar").exists()

        simple_lf = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
        assert simple_lf is not None
        simple_mod_paths = sorted(
            f.path for f in simple_lf.files if f.path.startswith("mods/")
        )
        assert simple_mod_paths == [
            "mods/athena-fabric.jar",
            "mods/chipped.jar",
            "mods/fusion-fabric.jar",
        ]

        # 2. Advanced Mode: inspect + install (async)
        adv_inspect = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("slimes.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert adv_inspect.status_code == 200, adv_inspect.text
        adv_install = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={
                "staged_pack_id": adv_inspect.json()["staged_pack_id"],
                "async_mode": True,
            },
            headers=api.headers,
        )
        assert adv_install.status_code == 202, adv_install.text
        op_id = adv_install.json()["operation_id"]
        assert op_id is not None
        assert str((await _wait_for_operation(op_id)).status) == "COMPLETED"

        assert (api.adv_root / "mods" / "chipped.jar").is_file()
        assert (api.adv_root / "mods" / "athena-fabric.jar").is_file()
        assert (api.adv_root / "mods" / "fusion-fabric.jar").is_file()
        assert not (api.adv_root / "mods" / "sodium-fabric.jar").exists()

        main_wt = api.adv_root / ".onx" / "worktrees" / "main"
        committed_lf = parse_lockfile((main_wt / "onx-jars.lock.json").read_bytes())
        adv_mod_paths = sorted(
            f.path for f in committed_lf.files if f.path.startswith("mods/")
        )
        assert adv_mod_paths == [
            "mods/athena-fabric.jar",
            "mods/chipped.jar",
            "mods/fusion-fabric.jar",
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("loader_type", ["paper", "vanilla"])
    async def test_modpack_inspect_and_install_reject_non_modded_loaders(
        self, p55_api: Any, loader_type: str
    ) -> None:
        api = p55_api
        non_modded_id = f"srv-nonmod-{loader_type}"
        await seed_server(
            non_modded_id,
            f"Non-modded {loader_type}",
            api.simple_root,
            server_type=loader_type,
            minecraft_version="1.20.4",
            status="STOPPED",
            mode="simple",
            owner_id=api.user["user_id"],
        )
        mrpack = _make_mrpack_bytes(files=[])
        inspect_res = await api.client.post(
            f"/api/v1/servers/{non_modded_id}/modpacks/inspect",
            files={"file": ("pack.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert inspect_res.status_code == 422, inspect_res.text
        assert inspect_res.json()["code"] == "VALIDATION_ERROR"

        install_res = await api.client.post(
            f"/api/v1/servers/{non_modded_id}/modpacks/install",
            json={"staged_pack_id": "staged-dummy"},
            headers=api.headers,
        )
        assert install_res.status_code == 422, install_res.text
        assert install_res.json()["code"] == "VALIDATION_ERROR"

    @pytest.mark.asyncio
    async def test_curseforge_missing_key_and_manual_download_unblock(
        self, p55_api: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        api = p55_api
        manual_jar = b"curseforge-manual-mod-jar"
        _, _, sha1 = _hashes(manual_jar)
        cf_zip = _make_cf_zip_bytes(
            files=[{"projectID": 1001, "fileID": 2002, "required": True}],
            overrides={"config/cf.cfg": b"cf=true\n"},
        )
        no_key = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("cf.zip", cf_zip, "application/zip")},
            headers=api.headers,
        )
        assert no_key.status_code == 409, no_key.text
        assert no_key.json()["code"] == "CURSEFORGE_API_KEY_MISSING"

        assert (
            await api.client.put(
                "/api/v1/settings/integrations/curseforge",
                json={"api_key": CF_SECRET_KEY},
                headers=api.headers,
            )
        ).status_code == 200

        async def _fake_fetch_file_metadata(
            api_key: str, file_ids: list[int], **_kwargs: Any
        ) -> dict[int, dict[str, Any]]:
            assert api_key == CF_SECRET_KEY and file_ids == [2002]
            return {
                2002: {
                    "id": 2002,
                    "modId": 1001,
                    "fileName": "blocked-mod.jar",
                    "fileLength": len(manual_jar),
                    "downloadUrl": None,
                    "hashes": [{"algo": 1, "value": sha1}],
                }
            }

        monkeypatch.setattr(
            "app.modules.versioning.infrastructure.curseforge_adapter._fetch_file_metadata",
            _fake_fetch_file_metadata,
        )
        inspected_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("cf.zip", cf_zip, "application/zip")},
            headers=api.headers,
        )
        assert inspected_res.status_code == 200, inspected_res.text
        inspected = inspected_res.json()
        assert inspected["has_unresolved_blockers"] is True
        staged_id = inspected["staged_pack_id"]

        blocked_install = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": staged_id},
            headers=api.headers,
        )
        assert blocked_install.status_code == 409
        assert blocked_install.json()["code"] == "MANUAL_DOWNLOAD_REQUIRED"

        bad_upload = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{staged_id}/manual-upload",
            files={"file": ("blocked-mod.jar", b"wrong-bytes", "application/java-archive")},
            data={"file_id": "2002"},
            headers=api.headers,
        )
        assert bad_upload.status_code in (422, 503)

        good_upload = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{staged_id}/manual-upload",
            files={"file": ("blocked-mod.jar", manual_jar, "application/java-archive")},
            data={"file_id": "2002"},
            headers=api.headers,
        )
        assert good_upload.status_code == 200, good_upload.text
        assert good_upload.json()["status"] == "planned"
        assert good_upload.json()["manual_blockers"][0]["resolved"] is True

        ok_install = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": staged_id},
            headers=api.headers,
        )
        assert ok_install.status_code == 200, ok_install.text
        assert ok_install.json()["status"] == "confirmed"
        assert (api.simple_root / "mods" / "blocked-mod.jar").read_bytes() == manual_jar

    @pytest.mark.asyncio
    async def test_modpack_install_sanitizes_utf16_stray_nul_and_binary_class_b_overrides(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        mod_bytes = b"modrinth-server-jar-bytes-nul-test"
        _, mod_sha512, mod_sha1 = _hashes(mod_bytes)
        mod_url = "https://cdn.modrinth.com/data/modNul/versions/1.0/modNul.jar"
        api.download_map[mod_url] = mod_bytes

        index_cfg_raw = b'{\n  "from_index": true\n}\n\x00'
        _, cfg_sha512, cfg_sha1 = _hashes(index_cfg_raw)
        cfg_url = "https://cdn.modrinth.com/data/modNul/versions/1.0/index_nul.json5"
        api.download_map[cfg_url] = index_cfg_raw

        utf16_text = '{\n  "utf16_config": true\n}\n'
        utf16_raw = b"\xff\xfe" + utf16_text.encode("utf-16-le")
        adventurez_raw = b'{\n  "spawn_rate": 1\n}\n\x00\x00'
        corrupt_binary_raw = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\xfd"

        mrpack = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/server-mod.jar",
                    "hashes": {"sha1": mod_sha1, "sha512": mod_sha512},
                    "fileSize": len(mod_bytes),
                    "downloads": [mod_url],
                    "env": {"server": "required", "client": "required"},
                },
                {
                    "path": "config/index_nul.json5",
                    "hashes": {"sha1": cfg_sha1, "sha512": cfg_sha512},
                    "fileSize": len(index_cfg_raw),
                    "downloads": [cfg_url],
                    "env": {"server": "required", "client": "required"},
                },
            ],
            overrides={
                "config/example.json5": utf16_raw,
                "config/adventurez.json5": adventurez_raw,
                "config/corrupt_binary.json5": corrupt_binary_raw,
            },
        )
        await api.lec_builder.ensure_lec("fabric/1.21.1/0.16.14/1.0.1")

        # 1. Simple mode: UTF-16 converted, stray NUL stripped, corrupt binary skipped
        simple_inspect = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect",
            files={"file": ("bettermc.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert simple_inspect.status_code == 200, simple_inspect.text
        simple_install = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": simple_inspect.json()["staged_pack_id"]},
            headers=api.headers,
        )
        assert simple_install.status_code == 200, simple_install.text
        simple_body = simple_install.json()
        assert simple_body["status"] == "confirmed"
        assert simple_body["base_overrides_count"] == 2
        assert (api.simple_root / "config" / "example.json5").read_bytes() == utf16_text.encode(
            "utf-8"
        )
        assert (
            api.simple_root / "config" / "adventurez.json5"
        ).read_bytes() == b'{\n  "spawn_rate": 1\n}\n'
        assert (
            api.simple_root / "config" / "index_nul.json5"
        ).read_bytes() == b'{\n  "from_index": true\n}\n'
        assert not (api.simple_root / "config" / "corrupt_binary.json5").exists()

        simple_op = await _wait_for_operation(simple_body["operation_id"])
        simple_logs = (simple_op.metadata_json or {}).get("logs") or []
        simple_warnings = [
            entry["line"] for entry in simple_logs if entry.get("level") == "warning"
        ]
        assert any(
            "Converted UTF-16" in line and "config/example.json5" in line
            for line in simple_warnings
        )
        assert any(
            "Stripped stray NUL" in line and "config/adventurez.json5" in line
            for line in simple_warnings
        )
        assert any(
            "Stripped stray NUL" in line and "config/index_nul.json5" in line
            for line in simple_warnings
        )
        assert any(
            "Skipped corrupt binary" in line and "config/corrupt_binary.json5" in line
            for line in simple_warnings
        )

        # 2. Advanced mode: commits cleanly without "contains a NUL byte" failure
        adv_inspect = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("bettermc.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert adv_inspect.status_code == 200, adv_inspect.text
        adv_install = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": adv_inspect.json()["staged_pack_id"], "async_mode": True},
            headers=api.headers,
        )
        assert adv_install.status_code == 202, adv_install.text
        adv_op = await _wait_for_operation(adv_install.json()["operation_id"])
        assert str(adv_op.status) == "COMPLETED", adv_op.error_message

        main_wt = api.adv_root / ".onx" / "worktrees" / "main"
        assert (main_wt / "config" / "example.json5").read_bytes() == utf16_text.encode("utf-8")
        assert (
            main_wt / "config" / "adventurez.json5"
        ).read_bytes() == b'{\n  "spawn_rate": 1\n}\n'
        assert not (main_wt / "config" / "corrupt_binary.json5").exists()
        assert (
            api.adv_root / "config" / "index_nul.json5"
        ).read_bytes() == b'{\n  "from_index": true\n}\n'

        adv_logs = (adv_op.metadata_json or {}).get("logs") or []
        adv_warnings = [entry["line"] for entry in adv_logs if entry.get("level") == "warning"]
        assert any(
            "Converted UTF-16" in line and "config/example.json5" in line
            for line in adv_warnings
        )
        assert any(
            "Stripped stray NUL" in line and "config/adventurez.json5" in line
            for line in adv_warnings
        )
        assert any(
            "Skipped corrupt binary" in line and "config/corrupt_binary.json5" in line
            for line in adv_warnings
        )

    def test_sanitize_modpack_class_b_bytes_and_strict_git_nul_guard(self) -> None:
        from app.api.v1.routers.modpacks_upgrades import _sanitize_modpack_class_b_bytes
        from app.modules.versioning.infrastructure.git_repository import _normalize_text

        # Fast path: clean UTF-8 returned untouched
        clean = b'{"ok": true}\n'
        sanitized, warn = _sanitize_modpack_class_b_bytes("config/clean.json5", clean)
        assert sanitized is clean
        assert warn is None

        # PNG files (e.g. server-icon.png) are untouched even with NUL bytes
        png = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
        sanitized, warn = _sanitize_modpack_class_b_bytes("server-icon.png", png)
        assert sanitized is png
        assert warn is None

        # UTF-16 BE BOM transcoded cleanly to UTF-8
        be_raw = b"\xfe\xff" + "hello = true\n".encode("utf-16-be")
        sanitized, warn = _sanitize_modpack_class_b_bytes("config/be.toml", be_raw)
        assert sanitized == b"hello = true\n"
        assert warn is not None and "UTF-16" in warn

        # High non-printable control-byte ratio skipped as binary
        ctrl_blob = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 14, 15, 16, 17, 18, 19, 20])
        sanitized, warn = _sanitize_modpack_class_b_bytes("config/ctrl.json5", ctrl_blob)
        assert sanitized is None
        assert warn is not None and "Skipped corrupt binary" in warn

        # Pure NUL bytes skipped as binary
        sanitized, warn = _sanitize_modpack_class_b_bytes("config/zeros.json5", b"\x00\x00\x00\x00")
        assert sanitized is None
        assert warn is not None and "Skipped corrupt binary" in warn

        # Strict Class-B Git security guard MUST remain enforced
        with pytest.raises(ValidationError, match="contains a NUL byte"):
            _normalize_text("config/adventurez.json5", b'{"a": 1}\x00')

    @pytest.mark.asyncio
    async def test_modpack_install_accepts_jsonc_and_falls_back_on_quirky_configs(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        mod_bytes = b"fabric-mod-payload-jsonc"
        _, sha512, sha1 = _hashes(mod_bytes)
        url = "https://cdn.modrinth.com/data/jsonc-pack/versions/1.0/mod.jar"
        api.download_map[url] = mod_bytes

        # Initialize the Advanced server's Git repo beforehand so INSTALL_MODPACK
        # exercises the full branch -> GitSaveCommitService.save -> GitMergeService.merge path.
        init_lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(),
        )
        GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, init_lockfile)

        lithostitched_json = (
            "\ufeff{\n"
            "  // If disabled, some mod compat features will be turned off.\n"
            "  /* Block comment\n"
            "     spanning multiple lines */\n"
            '  "homepage": "https://example.com//keep-this-url",\n'
            '  "breaks_seed_parity": true,\n'
            "}\n"
        ).encode("utf-8")
        quirky_json = b"{ unquoted_key: 'single-quoted', broken: }\n"
        quirky_toml = b"[section\nbroken = [1, 2\n"
        latin1_cfg = b"# Comment with Latin-1 caf\xe9\nenabled=true\n"

        mrpack = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/mod.jar",
                    "hashes": {"sha1": sha1, "sha512": sha512},
                    "env": {"client": "required", "server": "required"},
                    "downloads": [url],
                    "fileSize": len(mod_bytes),
                },
            ],
            overrides={
                "config/lithostitched.json": lithostitched_json,
                "config/quirky.json": quirky_json,
                "config/quirky.toml": quirky_toml,
                "config/latin1.cfg": latin1_cfg,
            },
        )
        await api.lec_builder.ensure_lec("fabric/1.21.1/0.16.14/1.0.1")

        adv_inspect = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("bettermc-jsonc.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert adv_inspect.status_code == 200, adv_inspect.text
        adv_install = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": adv_inspect.json()["staged_pack_id"], "async_mode": True},
            headers=api.headers,
        )
        assert adv_install.status_code == 202, adv_install.text
        adv_op = await _wait_for_operation(adv_install.json()["operation_id"])
        assert str(adv_op.status) == "COMPLETED", adv_op.error_message

        main_wt = api.adv_root / ".onx" / "worktrees" / "main"
        assert (main_wt / "config" / "lithostitched.json").read_bytes() == lithostitched_json
        assert (main_wt / "config" / "quirky.json").read_bytes() == quirky_json
        assert (main_wt / "config" / "quirky.toml").read_bytes() == quirky_toml
        assert (
            main_wt / "config" / "latin1.cfg"
        ).read_bytes() == "# Comment with Latin-1 café\nenabled=true\n".encode()

        adv_logs = (adv_op.metadata_json or {}).get("logs") or []
        adv_warnings = [entry["line"] for entry in adv_logs if entry.get("level") == "warning"]
        # Lenient JSONC parsed cleanly without needing a raw-text fallback warning
        assert not any("config/lithostitched.json" in line for line in adv_warnings)
        # Genuinely unparseable third-party configs fell back to raw text with warnings
        assert any(
            "config/quirky.json" in line and "stored as raw text" in line
            for line in adv_warnings
        )
        assert any(
            "config/quirky.toml" in line and "stored as raw text" in line
            for line in adv_warnings
        )
        assert any(
            "config/latin1.cfg" in line and "UTF-8" in line for line in adv_warnings
        )

    def test_jsonc_parser_secret_scan_and_strict_vs_modpack_save_commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.exceptions import SecretFileInGitForbiddenError
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_save_commit import (
            GitSaveCommitService,
            _validate_structured,
        )
        from app.modules.versioning.infrastructure.jsonc import loads_jsonc
        from app.modules.versioning.infrastructure.secret_scanner import assert_no_secrets

        # 1. Lenient JSONC parses BOM, //, /* */, trailing commas, and preserves strings
        parsed = loads_jsonc(
            '\ufeff{\n'
            '  // line comment\n'
            '  "url": "https://example.com//not-a-comment",\n'
            '  "escaped": "quote \\" // still in string",\n'
            '  /* block /* comment */\n'
            '  "items": [1, 2,],\n'
            '}\n'
        )
        assert parsed == {
            "url": "https://example.com//not-a-comment",
            "escaped": 'quote " // still in string',
            "items": [1, 2],
        }
        with pytest.raises(ValueError):
            loads_jsonc('{"key": }')
        with pytest.raises(ValueError, match="Unterminated block comment"):
            loads_jsonc('{"a": 1 /* unterminated')

        # 2. Secret scanner detects structured secrets inside JSONC and raw-text secrets
        #    inside unparseable configs
        with pytest.raises(SecretFileInGitForbiddenError):
            assert_no_secrets(
                "config/db.json",
                b'{\n  // creds\n  "database": { "password": "real-db-password", },\n}\n',
            )
        with pytest.raises(SecretFileInGitForbiddenError):
            assert_no_secrets(
                "config/broken.json",
                b"{ unparseable\nghp_0123456789abcdef0123456789abcdef0123\n",
            )

        # 3. Direct-edit strict validation remains enforced, while modpack fallback
        #    commits unparseable files with warnings and still enforces security guards.
        with pytest.raises(ValidationError, match="failed to parse"):
            _validate_structured("config/broken.json", b'{"key": }\n')

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        layout = ensure_host_state_layout()
        server_root = tmp_path / "servers" / "srv-jsonc-save"
        _write_basic_server_tree(server_root)
        server_id = "srv-jsonc-save"
        lf = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.14"),
            base_overrides={},
            files=(),
        )
        GitRepositoryService(layout).initialize(server_id, server_root, lf)
        branch = GitBranchService(layout).create_branch(server_id, server_root, "dev")
        assert branch.worktree_path is not None
        wt = branch.worktree_path
        (wt / "config").mkdir(parents=True, exist_ok=True)

        # Strict mode rejects unparseable JSON
        (wt / "config" / "broken.json").write_bytes(b'{"key": }\n')
        save_svc = GitSaveCommitService(layout)
        with pytest.raises(ValidationError, match="failed to parse"):
            save_svc.save(server_id, server_root, "dev", "Strict save")

        # Non-strict modpack mode commits with a warning
        res = save_svc.save(
            server_id,
            server_root,
            "dev",
            "Modpack install save",
            strict_config_parse=False,
        )
        assert "config/broken.json" in res.files
        assert any(
            "config/broken.json" in w and "stored as raw text" in w for w in res.warnings
        )

        # Non-strict mode MUST still reject raw-text secrets
        (wt / "config" / "leaky.json").write_bytes(
            b"{ broken json\nghp_0123456789abcdef0123456789abcdef0123\n"
        )
        with pytest.raises(SecretFileInGitForbiddenError):
            save_svc.save(
                server_id,
                server_root,
                "dev",
                "Leaky modpack save",
                strict_config_parse=False,
            )
        (wt / "config" / "leaky.json").unlink()

        # Non-strict mode MUST still reject conflict markers
        (wt / "config" / "conflict.json").write_bytes(
            b"<<<<<<< HEAD\n{a: 1}\n=======\n{a: 2}\n>>>>>>> theirs\n"
        )
        with pytest.raises(ValidationError, match="conflict markers"):
            save_svc.save(
                server_id,
                server_root,
                "dev",
                "Conflict modpack save",
                strict_config_parse=False,
            )

    @pytest.mark.asyncio
    async def test_modpack_install_skips_secret_override_without_weakening_direct_commit(
        self, p55_api: Any
    ) -> None:
        from app.core.exceptions import SecretFileInGitForbiddenError
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_runner import GitRunner
        from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService

        api = p55_api
        mod_bytes = b"fabric-mod-payload-secret-skip"
        _, sha512, sha1 = _hashes(mod_bytes)
        url = "https://cdn.modrinth.com/data/secret-skip/versions/1.0/mod.jar"
        api.download_map[url] = mod_bytes

        init_lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(),
        )
        GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, init_lockfile)

        secret_uuid = "f23f6395-b207-4bb9-a382-6e2a658fe89e"
        resourceful_web_json = (
            "{\n"
            '  "enabled": false,\n'
            '  "port": 7903,\n'
            '  "validator": {\n'
            '    "uuids": [],\n'
            '    "if": {\n'
            f'      "password": "{secret_uuid}",\n'
            '      "type": "password"\n'
            "    },\n"
            '    "type": "if"\n'
            "  }\n"
            "}\n"
        ).encode()
        clean_override = b'{\n  "breaks_seed_parity": true\n}\n'

        mrpack = _make_mrpack_bytes(
            mc_version="1.21.1",
            loader_key="fabric-loader",
            loader_version="0.16.14",
            files=[
                {
                    "path": "mods/mod.jar",
                    "hashes": {"sha1": sha1, "sha512": sha512},
                    "env": {"client": "required", "server": "required"},
                    "downloads": [url],
                    "fileSize": len(mod_bytes),
                },
            ],
            overrides={
                "config/resourceful-config-web.json": resourceful_web_json,
                "config/lithostitched.json": clean_override,
            },
        )
        await api.lec_builder.ensure_lec("fabric/1.21.1/0.16.14/1.0.1")

        adv_inspect = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/inspect",
            files={"file": ("bettermc-secret.mrpack", mrpack, "application/zip")},
            headers=api.headers,
        )
        assert adv_inspect.status_code == 200, adv_inspect.text
        adv_install = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/modpacks/install",
            json={"staged_pack_id": adv_inspect.json()["staged_pack_id"], "async_mode": True},
            headers=api.headers,
        )
        assert adv_install.status_code == 202, adv_install.text
        adv_op = await _wait_for_operation(adv_install.json()["operation_id"])
        assert str(adv_op.status) == "COMPLETED", adv_op.error_message

        main_wt = api.adv_root / ".onx" / "worktrees" / "main"
        assert (main_wt / "config" / "lithostitched.json").read_bytes() == clean_override
        assert not (main_wt / "config" / "resourceful-config-web.json").exists()
        assert not (api.adv_root / "config" / "resourceful-config-web.json").exists()

        # Verify the secret file is NOT in the committed Git tree and secret never entered Git
        repo_dir = api.layout.repo_dir(ADV_SERVER_ID)
        runner = GitRunner(repo_path=repo_dir / "repo.git", config_path=repo_dir / "gitconfig")
        tracked = runner.run("ls-tree", "-r", "--name-only", "main").stdout.splitlines()
        assert "config/lithostitched.json" in tracked
        assert "config/resourceful-config-web.json" not in tracked
        log_grep = runner.run("log", "--all", "-S", secret_uuid, "--oneline").stdout.strip()
        assert log_grep == ""

        # Verify WARNING was emitted in Operation Output
        adv_logs = (adv_op.metadata_json or {}).get("logs") or []
        adv_warnings = [entry["line"] for entry in adv_logs if entry.get("level") == "warning"]
        assert any(
            "config/resourceful-config-web.json" in line and "excluded from Git" in line
            for line in adv_warnings
        )

        # Direct GitSaveCommitService.save() (non-modpack path) MUST STILL reject the same file
        branch = GitBranchService(api.layout).create_branch(
            ADV_SERVER_ID, api.adv_root, "dev-secret-check"
        )
        assert branch.worktree_path is not None
        (branch.worktree_path / "config").mkdir(parents=True, exist_ok=True)
        (branch.worktree_path / "config" / "resourceful-config-web.json").write_bytes(
            resourceful_web_json
        )
        with pytest.raises(SecretFileInGitForbiddenError):
            GitSaveCommitService(api.layout).save(
                ADV_SERVER_ID,
                api.adv_root,
                "dev-secret-check",
                "Attempt direct commit of secret file",
            )

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("offline_addon_catalog")
    async def test_one_click_upgrade_simple_and_advanced_e2e_confirm_and_rollback(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        old_mod, new_mod, v3_mod = b"old-mod-v1", b"new-mod-v2", b"new-mod-v3"
        old_sha256, old_sha512, old_sha1 = _hashes(old_mod)
        _, new_sha512, new_sha1 = _hashes(new_mod)
        _, v3_sha512, v3_sha1 = _hashes(v3_mod)
        api.cas.put_bytes(old_mod)
        new_url = "https://cdn.modrinth.com/data/proj1/versions/v2/mod-v2.jar"
        v3_url = "https://cdn.modrinth.com/data/proj1/versions/v3/mod-v3.jar"
        api.download_map[new_url] = new_mod
        api.download_map[v3_url] = v3_mod

        api.fake_modrinth.updates[old_sha512] = _ver(
            "v2",
            "proj1",
            filename="mod-v2.jar",
            url=new_url,
            sha1=new_sha1,
            sha512=new_sha512,
            environment=None,
            game_versions=("1.21.1", "1.21.2"),
        )
        api.fake_modrinth.updates[new_sha512] = _ver(
            "v3",
            "proj1",
            filename="mod-v3.jar",
            url=v3_url,
            sha1=v3_sha1,
            sha512=v3_sha512,
            environment=None,
            game_versions=("1.21.2",),
        )
        for key in (
            "fabric/1.20.4/0.16.0/1.0.1",
            "fabric/1.21.1/0.16.5/1.0.1",
            "fabric/1.21.2/0.16.5/1.0.1",
        ):
            await api.lec_builder.ensure_lec(key)

        base_lf = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(
                LockfileFile(
                    path="mods/mod.jar",
                    sha256=old_sha256,
                    size=len(old_mod),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                    sha512=old_sha512,
                    sha1=old_sha1,
                    project_id="proj1",
                    version_id="v1",
                ),
            ),
        )
        LockfileService(api.layout).write(SIMPLE_SERVER_ID, base_lf)
        (api.simple_root / "mods").mkdir(parents=True, exist_ok=True)
        (api.simple_root / "mods" / "mod.jar").write_bytes(old_mod)

        # Simple mode: Plan -> prepare-test (409) -> Apply -> Banner + 72h -> Confirm
        plan_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.1",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.1/0.16.5/1.0.1",
            },
            headers=api.headers,
        )
        assert plan_res.status_code == 201, plan_res.text
        simple_upg_id = plan_res.json()["id"]
        assert plan_res.json()["status"] == "planned"
        assert plan_res.json()["mode"] == "simple"

        prep_simple = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{simple_upg_id}/prepare-test",
            json={},
            headers=api.headers,
        )
        assert prep_simple.status_code == 409
        assert prep_simple.json()["code"] == "SERVER_MODE_VERSIONING_DISABLED"

        apply_simple = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{simple_upg_id}/apply",
            json={},
            headers=api.headers,
        )
        assert apply_simple.status_code == 200, apply_simple.text
        assert apply_simple.json()["status"] == "confirmed"
        assert apply_simple.json()["pinned_until_confirm"] is False
        assert apply_simple.json()["health_gate_passed"] is True

        async with database.session_factory() as session:
            row = await session.get(ServerUpgradeModel, simple_upg_id)
            assert row is not None
            cast(Any, row).updated_at = datetime.now(UTC) - timedelta(hours=73)
            await session.commit()

        listed = (
            await api.client.get(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades", headers=api.headers
            )
        ).json()
        assert listed["banner_active"] is False
        assert listed["reminder_72h_overdue"] is False
        assert listed["active_upgrade"] is None
        assert (
            await api.client.get(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{simple_upg_id}", headers=api.headers
            )
        ).json()["reminder_72h_overdue"] is False

        confirm_res = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{simple_upg_id}/confirm",
            headers=api.headers,
        )
        assert confirm_res.status_code == 200
        assert confirm_res.json()["status"] == "confirmed"
        assert confirm_res.json()["pinned_until_confirm"] is False
        assert (
            await api.client.get(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades", headers=api.headers
            )
        ).json()["banner_active"] is False

        # Simple mode: Test Boot fail -> automatic triad rollback
        plan_fail = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.2",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.2/0.16.5/1.0.1",
            },
            headers=api.headers,
        )
        assert plan_fail.status_code == 201
        api.health_gate_state["passed"] = False
        api.health_gate_state["reason"] = "DataVersion below target"
        apply_fail = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{plan_fail.json()['id']}/apply",
            json={},
            headers=api.headers,
        )
        assert apply_fail.status_code == 200
        assert apply_fail.json()["status"] == "rolled_back"
        assert apply_fail.json()["health_gate_passed"] is False
        restored_lf = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
        assert restored_lf is not None and restored_lf.mc == "1.21.1"
        api.health_gate_state["passed"] = True
        api.health_gate_state["reason"] = None

        # Advanced mode: Plan -> Prepare-Test -> Apply -> Emergency Rollback
        GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, base_lf)
        LockfileService(api.layout).write(ADV_SERVER_ID, base_lf)

        adv_plan = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.1",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.1/0.16.5/1.0.1",
            },
            headers=api.headers,
        )
        assert adv_plan.status_code == 201
        adv_upg_id = adv_plan.json()["id"]

        prep_adv = await api.client.post(
            f"/api/v1/servers/{ADV_SERVER_ID}/upgrades/{adv_upg_id}/prepare-test",
            json={"target_slug": "1.21.1", "start_test": True},
            headers=api.headers,
        )
        assert prep_adv.status_code == 200, prep_adv.text
        assert prep_adv.json()["upgrade"]["status"] == "testing"
        assert prep_adv.json()["upgrade"]["upgrade_branch"] == "upgrade-1.21.1"
        assert prep_adv.json()["runtime"]["branch_name"] == "upgrade-1.21.1"

        adv_branches = await api.client.get(
            f"/api/v1/servers/{ADV_SERVER_ID}/versioning/branches", headers=api.headers
        )
        assert "upgrade-1.21.1" in {b["name"] for b in adv_branches.json()}

        assert (
            await api.client.post(
                f"/api/v1/servers/{ADV_SERVER_ID}/upgrades/{adv_upg_id}/apply",
                json={},
                headers=api.headers,
            )
        ).json()["status"] == "confirmed"
        assert (
            await api.client.post(
                f"/api/v1/servers/{ADV_SERVER_ID}/upgrades/{adv_upg_id}/rollback",
                json={"reason": "player reported issue"},
                headers=api.headers,
            )
        ).json()["status"] == "rolled_back"

        simple_types = {
            i["event_type"]
            for i in (
                await api.client.get(
                    f"/api/v1/servers/{SIMPLE_SERVER_ID}/activity?limit=100", headers=api.headers
                )
            ).json()["items"]
        }
        assert {
            "upgrade.planned",
            "upgrade.applied",
            "upgrade.confirmed",
            "upgrade.rolled_back",
        } <= simple_types

        adv_types = {
            i["event_type"]
            for i in (
                await api.client.get(
                    f"/api/v1/servers/{ADV_SERVER_ID}/activity?limit=100", headers=api.headers
                )
            ).json()["items"]
        }
        assert {
            "upgrade.planned",
            "upgrade.branch_prepared",
            "upgrade.test_started",
            "upgrade.applied",
            "upgrade.rolled_back",
        } <= adv_types

    @pytest.mark.asyncio
    async def test_p55_server_settings_and_host_lec_endpoints(
        self, p55_api: Any, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _install_public_dns(monkeypatch)
        api = p55_api
        for sid in (SIMPLE_SERVER_ID, ADV_SERVER_ID):
            g = await api.client.get(f"/api/v1/servers/{sid}/p55-settings", headers=api.headers)
            assert g.status_code == 200
            # No per-server startup override: unified resolution falls back to
            # the live 400 default, not the legacy health-gate column (300).
            assert g.json()["health_gate_boot_timeout_seconds"] == 400
            assert "cdn.modrinth.com" in g.json()["default_allowed_hosts"]

            u = await api.client.put(
                f"/api/v1/servers/{sid}/p55-settings",
                json={
                    "health_gate_boot_timeout_seconds": 600,
                    "install_optional_server_files": False,
                    "allow_experimental_paper_builds": True,
                    "download_host_allowlist": ["Example.COM", "example.com"],
                },
                headers=api.headers,
            )
            assert u.status_code == 200
            assert u.json()["health_gate_boot_timeout_seconds"] == 600
            assert u.json()["install_optional_server_files"] is False
            assert u.json()["allow_experimental_paper_builds"] is True
            assert u.json()["download_host_allowlist"] == ["example.com"]

        # Unified override: the legacy p55 write lands on
        # ``startup_timeout_seconds``; the legacy health-gate column is untouched.
        async with database.session_factory() as session:
            for sid in (SIMPLE_SERVER_ID, ADV_SERVER_ID):
                row = await session.get(ServerModel, sid)
                assert row is not None
                assert row.startup_timeout_seconds == 600
                assert row.health_gate_boot_timeout_seconds == 300

        # Gate range widened to the startup range 30..1800: boundaries and the
        # formerly rejected 299/901 are accepted; only outside values fail.
        for ok_timeout in (30, 299, 901, 1800):
            ok_res = await api.client.put(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings",
                json={"health_gate_boot_timeout_seconds": ok_timeout},
                headers=api.headers,
            )
            assert ok_res.status_code == 200, (ok_timeout, ok_res.text)
            assert ok_res.json()["health_gate_boot_timeout_seconds"] == ok_timeout
        for bad_timeout in (29, 1801):
            assert (
                await api.client.put(
                    f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings",
                    json={"health_gate_boot_timeout_seconds": bad_timeout},
                    headers=api.headers,
                )
            ).status_code == 422
        restore = await api.client.put(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings",
            json={"health_gate_boot_timeout_seconds": 600},
            headers=api.headers,
        )
        assert restore.status_code == 200
        assert restore.json()["health_gate_boot_timeout_seconds"] == 600
        for bad_host in ("127.0.0.1", "https://example.com", "*.example.com"):
            assert (
                await api.client.put(
                    f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings",
                    json={"download_host_allowlist": [bad_host]},
                    headers=api.headers,
                )
            ).status_code == 422

        pre_sync = await api.client.post(
            "/api/v1/lec/prewarm",
            json={
                "loader_id": "fabric",
                "mc_version": "1.20.4",
                "loader_version": "0.16.0",
                "installer_version": "1.0.1",
                "async_mode": False,
            },
            headers=api.headers,
        )
        assert pre_sync.status_code == 201
        assert pre_sync.json()["lec_key"] == "fabric/1.20.4/0.16.0/1.0.1"
        assert pre_sync.json()["status"] == "ready"

        pre_async = await api.client.post(
            "/api/v1/lec/prewarm",
            json={"lec_key": "paper/1.20.4/499", "async_mode": True},
            headers=api.headers,
        )
        assert pre_async.status_code == 202
        assert str((await _wait_for_operation(pre_async.json()["operation_id"])).status) == (
            "COMPLETED"
        )

        keys = [
            e["lec_key"]
            for e in (await api.client.get("/api/v1/lec/entries", headers=api.headers)).json()
        ]
        assert "fabric/1.20.4/0.16.0/1.0.1" in keys and "paper/1.20.4/499" in keys

        async with database.session_factory() as session:
            row = await session.get(LoaderEnvCacheEntryModel, "paper/1.20.4/499")
            assert row is not None
            cast(Any, row).last_used_at = datetime.now(UTC) - timedelta(days=10)
            await session.commit()

        gc_res = await api.client.post(
            "/api/v1/lec/gc", json={"min_age_days": 7}, headers=api.headers
        )
        assert gc_res.status_code == 200
        assert "paper/1.20.4/499" in gc_res.json()["pruned_lec_keys"]

        loader = pre_sync.json()["lec_key"]
        keep = api.cas.put_bytes(b"referenced mod")
        discard = api.cas.put_bytes(b"unreferenced mod")
        old = (datetime.now(UTC) - timedelta(days=8)).timestamp()
        for digest in (keep, discard):
            os.utime(api.cas.blob_path(digest), (old, old))
        LockfileService(api.layout).write(
            SIMPLE_SERVER_ID,
            LockfileV21(
                format=2,
                mc="1.20.4",
                loader=LoaderRef(id="fabric", version="0.16.0"),
                lec=LecRef(key=loader),
                base_overrides={},
                files=(LockfileFile(
                    path="mods/mod.jar",
                    sha256=keep,
                    size=len(b"referenced mod"),
                    optional=False,
                    env_server=EnvServer.REQUIRED,
                    origin=Origin.MODRINTH,
                ),),
            ),
        )

        entries = await api.client.get("/api/v1/lec/entries", headers=api.headers)
        entry = next(item for item in entries.json() if item["lec_key"] == loader)
        assert entry["used_by"][0]["server_id"] == SIMPLE_SERVER_ID
        assert entry["used_by"][0]["name"]
        assert entry["reference_status"] == "in_use"
        assert entry["orphan_server_ids"] == []
        usage = await api.client.get("/api/v1/lec/usage", headers=api.headers)
        assert usage.status_code == 200, usage.text
        assert usage.json()["loader_bytes"] > 0
        assert usage.json()["modpack_file_count"] == 2
        assert usage.json()["modpack_bytes"] == len(b"referenced modunreferenced mod")
        assert usage.json()["orphaned_server_count"] == 0
        assert usage.json()["orphaned_bytes"] == 0

        cleanup = await api.client.post(
            "/api/v1/lec/gc", json={"scope": "modpacks"}, headers=api.headers
        )
        assert cleanup.status_code == 200, cleanup.text
        assert cleanup.json()["pruned_cas_digests"] == [discard]
        assert cleanup.json()["pruned_lec_keys"] == []
        assert api.cas.has(keep)

        deletion = {"scope": "loaders", "lec_key": loader}
        blocked = await api.client.post("/api/v1/lec/gc", json=deletion, headers=api.headers)
        assert blocked.status_code == 409, blocked.text

        # Move the only reference to leftover host data for a deleted server:
        # listing and deletion must now agree that the loader is orphaned.
        orphan_lock = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            lec=LecRef(key=loader),
            base_overrides={},
            files=(LockfileFile(
                path="mods/mod.jar",
                sha256=keep,
                size=len(b"referenced mod"),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.MODRINTH,
            ),),
        )
        _write_file(
            api.layout.server_meta / "srv-gone" / "onx-jars.lock.json",
            dump_lockfile(orphan_lock),
        )
        (api.layout.server_meta_dir(SIMPLE_SERVER_ID) / "onx-jars.lock.json").unlink()

        entries = await api.client.get("/api/v1/lec/entries", headers=api.headers)
        entry = next(item for item in entries.json() if item["lec_key"] == loader)
        assert entry["used_by"] == []
        assert entry["reference_status"] == "orphaned"
        assert entry["orphan_server_ids"] == ["srv-gone"]
        usage = await api.client.get("/api/v1/lec/usage", headers=api.headers)
        assert usage.json()["orphaned_server_count"] >= 1
        assert usage.json()["orphaned_bytes"] > 0

        removed = await api.client.post("/api/v1/lec/gc", json=deletion, headers=api.headers)
        assert removed.status_code == 200, removed.text
        assert removed.json()["pruned_lec_keys"] == [loader]
        assert api.cas.has(keep)

        swept = await api.client.post(
            "/api/v1/lec/gc",
            json={"scope": "all", "min_age_days": 0, "purge_orphans": True},
            headers=api.headers,
        )
        assert swept.status_code == 200, swept.text
        assert "srv-gone" in swept.json()["pruned_orphan_server_ids"]
        assert not (api.layout.server_meta / "srv-gone").exists()
        assert not api.cas.has(keep)

    @pytest.mark.asyncio
    async def test_p55_rbac_unauthenticated_and_activity_log_zero_secret_leakage(
        self, p55_api: Any
    ) -> None:
        api = p55_api
        viewer_id = "usr-p55-viewer"
        await seed_user(viewer_id, "p55viewer", role="viewer", email="viewer@test.com")
        await seed_membership("mem-p55-viewer", SIMPLE_SERVER_ID, viewer_id, "viewer")
        viewer_headers = await seed_api_key(viewer_id, ["server:read", "settings:read"])

        upg_row = await api.upgrade_service._upgrade_repo.create(
            server_id=SIMPLE_SERVER_ID,
            target_mc="1.21.1",
            target_loader_id="fabric",
            target_loader_version="0.16.5",
            mode="simple",
        )
        all_routes: list[tuple[str, str, dict[str, Any] | None]] = [
            ("GET", "/api/v1/settings/integrations/curseforge", None),
            ("PUT", "/api/v1/settings/integrations/curseforge", {"api_key": CF_SECRET_KEY}),
            ("DELETE", "/api/v1/settings/integrations/curseforge", None),
            ("GET", "/api/v1/lec/entries", None),
            ("POST", "/api/v1/lec/prewarm", {"lec_key": "paper/1.20.4/499"}),
            ("POST", "/api/v1/lec/gc", {"min_age_days": 7}),
            ("GET", f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings", None),
            ("PUT", f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings", {}),
            ("POST", f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/inspect", None),
            (
                "POST",
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/modpacks/install",
                {"staged_pack_id": "x"},
            ),
            ("GET", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades", None),
            ("GET", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}", None),
            (
                "POST",
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
                {
                    "target_mc": "1.21.1",
                    "target_loader_id": "fabric",
                    "target_loader_version": "0.16.5",
                },
            ),
            (
                "POST",
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}/manual-upload",
                None,
            ),
            ("POST", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}/prepare-test", {}),
            ("POST", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}/apply", {}),
            ("POST", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}/confirm", None),
            ("POST", f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upg_row.id}/rollback", {}),
        ]
        assert len(all_routes) == 18

        for method, path, body in all_routes:
            res = (
                await api.client.request(method, path)
                if body is None
                else await api.client.request(method, path, json=body)
            )
            assert res.status_code == 401, (method, path, res.text)

        host_global_get_routes = {
            "/api/v1/settings/integrations/curseforge",
            "/api/v1/lec/entries",
        }
        for method, path, body in all_routes:
            if method == "GET":
                res = await api.client.get(path, headers=viewer_headers)
                if path in host_global_get_routes:
                    assert res.status_code == 403, (path, res.text)
                    assert (await api.client.get(path, headers=api.headers)).status_code == 200
                else:
                    assert res.status_code == 200, (path, res.text)
            else:
                if path.endswith("/modpacks/inspect") or path.endswith("/manual-upload"):
                    res = await api.client.post(
                        path,
                        files={"file": ("dummy.zip", b"zip", "application/zip")},
                        headers=viewer_headers,
                    )
                elif body is None:
                    res = await api.client.request(method, path, headers=viewer_headers)
                else:
                    res = await api.client.request(method, path, json=body, headers=viewer_headers)
                assert res.status_code == 403, (method, path, res.text)

        await api.client.put(
            "/api/v1/settings/integrations/curseforge",
            json={"api_key": CF_SECRET_KEY},
            headers=api.headers,
        )
        await api.client.put(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/p55-settings",
            json={"health_gate_boot_timeout_seconds": 450},
            headers=api.headers,
        )
        act_res = await api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/activity?limit=100", headers=api.headers
        )
        assert act_res.status_code == 200
        assert "server.p55_settings_updated" in {i["event_type"] for i in act_res.json()["items"]}
        assert CF_SECRET_KEY not in act_res.text

    @pytest.mark.asyncio
    async def test_health_gate_factory_and_plan_accepts_keep_paths(
        self, p55_api: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.routers.modpacks_upgrades import get_upgrade_health_gate_factory

        api = p55_api
        factory = get_upgrade_health_gate_factory()
        async with database.session_factory() as session:
            srv = await session.get(ServerModel, SIMPLE_SERVER_ID)
            assert srv is not None
            srv.startup_timeout_seconds = 450
            # Legacy decoy: the gate factory must ignore this column.
            srv.health_gate_boot_timeout_seconds = 900
            srv.primary_world = "survival_world"
            gate = factory(
                type("_Upg", (), {"target_mc": "1.21.1", "server_id": SIMPLE_SERVER_ID})(), srv
            )
        assert isinstance(gate, UpgradeHealthGateEvaluator)
        assert gate._boot_timeout_seconds == 450
        assert gate._world_name == "survival_world"
        assert gate._target_mc == "1.21.1"

        api.fake_modrinth.updates.clear()
        kept_bytes = b"legacy-spigot-plugin-bytes"
        k_sha256, k_sha512, k_sha1 = _hashes(kept_bytes)
        api.cas.put_bytes(kept_bytes)
        LockfileService(api.layout).write(
            SIMPLE_SERVER_ID,
            LockfileV21(
                format=2,
                mc="1.20.4",
                loader=LoaderRef(id="paper", version="latest"),
                base_overrides={},
                files=(
                    LockfileFile(
                        path="plugins/LegacyShop.jar",
                        sha256=k_sha256,
                        size=len(kept_bytes),
                        optional=False,
                        env_server=EnvServer.REQUIRED,
                        origin=Origin.MODRINTH,
                        sha512=k_sha512,
                        sha1=k_sha1,
                        project_id="legacy-shop",
                        version_id="v1",
                    ),
                ),
            ),
        )
        (api.simple_root / "plugins").mkdir(parents=True, exist_ok=True)
        (api.simple_root / "plugins" / "LegacyShop.jar").write_bytes(kept_bytes)

        paper = PaperBuildResolution(
            mc_version="1.21.4",
            build_id=113,
            download_url="https://fill.papermc.io/paper-1.21.4-113.jar",
            sha256="a" * 64,
            size=1024,
            java_min_major=21,
            channel="default",
        )
        monkeypatch.setattr(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_paper_build",
            AsyncMock(return_value=paper),
        )

        plan_kept = await api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.4",
                "target_loader_id": "paper",
                "target_loader_version": "latest",
                "keep_paths": ["plugins/LegacyShop.jar"],
            },
            headers=api.headers,
        )
        assert plan_kept.status_code == 201, plan_kept.text
        body = plan_kept.json()
        assert body["status"] == "planned"
        assert body["matrix"]["has_blockers"] is False
        assert body["matrix"]["kept_paths"] == ["plugins/LegacyShop.jar"]
        entry = body["matrix"]["entries"][0]
        assert entry["path"] == "plugins/LegacyShop.jar"
        assert entry["kept_by_operator"] is True
        assert entry["action_label"] == "kept_current"
        assert entry["is_blocker"] is False

    @pytest.mark.asyncio
    async def test_active_pinned_upgrade_never_shadowed_by_planned_row_and_blocks_replan(
        self, p55_api: Any
    ) -> None:
        pinned_id, planned_id = str(uuid.uuid4()), str(uuid.uuid4())
        async with database.session_factory() as session:
            session.add_all(
                [
                    ServerUpgradeModel(
                        id=pinned_id,
                        server_id=SIMPLE_SERVER_ID,
                        kind="upgrade",
                        mode="simple",
                        status="active_pinned",
                        source_mc="1.20.4",
                        target_mc="1.21.4",
                        source_loader_id="paper",
                        target_loader_id="paper",
                        target_loader_version="latest",
                        pinned_until_confirm=True,
                        health_gate_passed=True,
                    ),
                    ServerUpgradeModel(
                        id=planned_id,
                        server_id=SIMPLE_SERVER_ID,
                        kind="upgrade",
                        mode="simple",
                        status="planned",
                        source_mc="1.21.4",
                        target_mc="1.21.11",
                        source_loader_id="paper",
                        target_loader_id="paper",
                        target_loader_version="latest",
                        pinned_until_confirm=False,
                    ),
                ]
            )
            await session.commit()

        listed = await p55_api.client.get(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades", headers=p55_api.headers
        )
        assert listed.status_code == 200
        body = listed.json()
        assert body["banner_active"] is True
        assert body["active_upgrade"]["id"] == pinned_id
        assert body["active_upgrade"]["status"] == "active_pinned"

        replan = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.11",
                "target_loader_id": "paper",
                "target_loader_version": "latest",
            },
            headers=p55_api.headers,
        )
        assert replan.status_code == 409
        assert "confirmation" in replan.text.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("server_id", [SIMPLE_SERVER_ID, ADV_SERVER_ID])
    @pytest.mark.parametrize(
        ("fault", "async_mode"), [("write", False), ("missing", True), ("corrupt", True)]
    )
    async def test_live_upgrade_rejects_unverified_tier1_backup(
        self,
        p55_api: Any,
        monkeypatch: pytest.MonkeyPatch,
        server_id: str,
        fault: str,
        async_mode: bool,
    ) -> None:
        uploads: list[str] = []
        persisted_phases: list[str] = []
        write_journal = RefreshJournalRepository._write_json

        def capture_phase(repository: RefreshJournalRepository, record: Any) -> None:
            write_journal(repository, record)
            if record.server_id == server_id:
                persisted_phases.append(record.phase)

        monkeypatch.setattr(RefreshJournalRepository, "_write_json", capture_phase)

        class _FaultyStorage(LocalStorage):
            async def write(self, path: str, data: bytes) -> StorageResult:
                uploads.append(path)
                if fault == "write":
                    raise OSError("Injected backup storage write failure")
                result = await super().write(path, data)
                if fault == "missing":
                    await self.delete(path)
                else:
                    # Preserve the byte count so size alone cannot pass verification.
                    (self.base_path / path).write_bytes(bytes([data[0] ^ 1]) + data[1:])
                return result

        api = p55_api
        storage = _FaultyStorage(str(api.tmp_path / "tier1"))
        monkeypatch.setattr("app.api.deps.build_storage_backend", lambda _settings: storage)
        monkeypatch.setattr(
            "app.api.deps.build_backup_encryption", lambda _path: BackupEncryption(key=b"k" * 32)
        )
        api.refresh_options["backup_service"] = Tier1BackupServiceAdapter()
        api.runtime.running = False
        root = api.adv_root if server_id == ADV_SERVER_ID else api.simple_root
        lockfiles = LockfileService(api.layout)
        source_lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="fabric", version="0.16.0"),
            base_overrides={},
            files=(),
        )
        lockfiles.write(server_id, source_lockfile)
        branch_service = GitBranchService(api.layout)
        main_before = None
        if server_id == ADV_SERVER_ID:
            GitRepositoryService(api.layout).initialize(server_id, root, source_lockfile)
            main_before = branch_service.get_branch(server_id, root, "main")
            assert main_before is not None

        upgrades_url = f"/api/v1/servers/{server_id}/upgrades"
        plan = await api.client.post(
            f"{upgrades_url}/plan",
            json={
                "target_mc": "1.21.1",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.1/0.16.5/1.0.1",
            },
            headers=api.headers,
        )
        assert plan.status_code == 201, plan.text
        assert plan.json()["targets_main"] is True
        upgrade_id = plan.json()["id"]
        upgrade_url = f"{upgrades_url}/{upgrade_id}"
        lockfile_path = lockfiles.path_for(server_id)
        tracked_paths = (
            root / "world" / "level.dat",
            root / "server.properties",
            root / "server.jar",
            lockfile_path,
        )
        before = [(path.stat().st_ino, path.read_bytes()) for path in tracked_paths]
        live_inode = root.stat().st_ino

        apply = await api.client.post(
            f"{upgrade_url}/apply", json={"async_mode": async_mode}, headers=api.headers
        )
        if async_mode:
            assert apply.status_code == 202, apply.text
            accepted = apply.json()
            assert accepted["status"] == "applying"
            assert accepted["pre_upgrade_backup_id"] is None
            await _wait_for_operation(accepted["operation_id"])
        else:
            assert apply.status_code == 409, apply.text
            assert apply.json()["code"] == "CONFLICT"

        assert len(uploads) == 1
        assert "BACKED_UP" not in persisted_phases
        assert persisted_phases[-1] == "FAILED_CLEAN"
        backup_id = uploads[0].split(".", 1)[0]
        async with database.session_factory() as session:
            job = await session.get(BackupJobModel, backup_id)
            assert job is not None and job.status == "failed" and not job.pinned
            server = await session.get(ServerModel, server_id)
            assert server is not None and server.minecraft_version == "1.20.4"
            assert server.server_type == "fabric"
        assert not await storage.exists(uploads[0])

        failed_response = await api.client.get(upgrade_url, headers=api.headers)
        assert failed_response.status_code == 200
        failed = failed_response.json()
        assert failed["status"] == "failed"
        assert failed["error_code"] == "CONFLICT"
        assert failed["pre_upgrade_backup_id"] is None
        assert not failed["pinned_until_confirm"]
        assert not failed["health_gate_passed"]
        operation_response = await api.client.get(
            f"/api/v1/operations/{failed['operation_id']}", headers=api.headers
        )
        assert operation_response.status_code == 200
        operation = operation_response.json()
        assert operation["status"] == "FAILED"
        assert operation["failure_code"] == "CONFLICT"
        assert "Restore point ready" not in operation_response.text
        steps = {step["step_id"]: step for step in operation["steps"]}
        for step_id in ("STAGE_FILES", "SWAP_LIVE_TREE", "HEALTH_GATE", "FINALIZE"):
            assert steps[step_id]["started_at"] is None

        assert root.stat().st_ino == live_inode
        assert [(path.stat().st_ino, path.read_bytes()) for path in tracked_paths] == before
        rollback_lockfile = lockfile_path.parent / f"onx-jars.pre-upgrade.{upgrade_id}.lock.json"
        assert not rollback_lockfile.exists()
        assert not root.with_name(f"{root.name}.staging").exists()
        assert not api.runtime.events
        if main_before is not None:
            main_after = branch_service.get_branch(server_id, root, "main")
            assert main_after is not None and main_after.sha == main_before.sha
        activity = await api.client.get(
            f"/api/v1/servers/{server_id}/activity?limit=100", headers=api.headers
        )
        assert activity.status_code == 200
        assert "upgrade.applied" not in {entry["event_type"] for entry in activity.json()["items"]}

    @pytest.mark.asyncio
    async def test_health_gate_rollback_fails_operation_with_step_and_reason(
        self, p55_api: Any
    ) -> None:
        p55_api.health_gate_state["passed"] = False
        p55_api.health_gate_state["reason"] = "expected >= 4671 for MC 1.21.11, found 4189"

        plan_res = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.1",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.1/0.16.5/1.0.1",
            },
            headers=p55_api.headers,
        )
        assert plan_res.status_code == 201
        upgrade_id = plan_res.json()["id"]

        apply_res = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upgrade_id}/apply",
            json={"resolved_conflicts": {}, "async_mode": False},
            headers=p55_api.headers,
        )
        assert apply_res.status_code == 200
        upg = apply_res.json()
        assert upg["status"] == "rolled_back"
        assert "expected >= 4671 for MC 1.21.11" in (upg["error_message"] or "")
        assert upg["operation_id"]

        op = (
            await p55_api.client.get(
                f"/api/v1/operations/{upg['operation_id']}", headers=p55_api.headers
            )
        ).json()
        assert op["status"] == "FAILED"
        assert op["failure_code"] == "UPGRADE_ROLLED_BACK"
        assert "expected >= 4671 for MC 1.21.11" in (op["error_message"] or "")
        assert [s["step_id"] for s in op["steps"]] == [
            "PREPARE_AND_DOWNLOAD",
            "BACKUP_AND_MERGE",
            "STAGE_FILES",
            "SWAP_LIVE_TREE",
            "HEALTH_GATE",
            "FINALIZE",
        ]

    @pytest.mark.asyncio
    async def test_background_server_upgrade_commits_incremental_steps_logs_and_clean_cancel(
        self, p55_api: Any
    ) -> None:
        p55_api.health_gate_state["passed"] = True
        p55_api.health_gate_state["reason"] = None

        plan_res = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.1",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.1/0.16.5/1.0.1",
            },
            headers=p55_api.headers,
        )
        assert plan_res.status_code == 201
        upgrade_id = plan_res.json()["id"]

        apply_res = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upgrade_id}/apply",
            json={"resolved_conflicts": {}, "async_mode": True},
            headers=p55_api.headers,
        )
        assert apply_res.status_code == 202
        assert apply_res.json()["status"] == "applying"
        op_id = apply_res.json()["operation_id"]
        assert op_id

        final_op: dict[str, Any] = {}
        for _ in range(200):
            final_op = (
                await p55_api.client.get(f"/api/v1/operations/{op_id}", headers=p55_api.headers)
            ).json()
            if final_op["status"] in ("COMPLETED", "FAILED", "CANCELLED"):
                break
            await asyncio.sleep(0.01)

        assert final_op["status"] == "COMPLETED", final_op
        log_lines = [e.get("line", "") for e in (final_op.get("metadata", {}).get("logs") or [])]
        assert len(log_lines) >= 4
        assert any("Staging server core" in line for line in log_lines)
        assert any("Swapping live directory" in line for line in log_lines)
        assert any("Boot Check" in line for line in log_lines)

        assert (
            await p55_api.client.post(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upgrade_id}/confirm",
                headers=p55_api.headers,
            )
        ).status_code == 200

        # Cancel Operation cleanly cancels task + resets server_upgrades.status back to planned
        plan2 = await p55_api.client.post(
            f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/plan",
            json={
                "target_mc": "1.21.2",
                "target_loader_id": "fabric",
                "target_loader_version": "0.16.5",
                "target_lec_key": "fabric/1.21.2/0.16.5/1.0.1",
            },
            headers=p55_api.headers,
        )
        assert plan2.status_code == 201
        upgrade2_id = plan2.json()["id"]

        gate_entered = asyncio.Event()
        orig_exec = p55_api.upgrade_service.execute_simple_upgrade

        async def _slow_exec(*args: Any, **kwargs: Any) -> Any:
            on_log = kwargs.get("on_log")
            if on_log is not None:
                await on_log("Simulating long download for cancel test...")
            gate_entered.set()
            await asyncio.sleep(30.0)
            return await orig_exec(*args, **kwargs)

        p55_api.upgrade_service.execute_simple_upgrade = _slow_exec
        try:
            apply2 = await p55_api.client.post(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upgrade2_id}/apply",
                json={"resolved_conflicts": {}, "async_mode": True},
                headers=p55_api.headers,
            )
            assert apply2.status_code == 202
            op2_id = apply2.json()["operation_id"]
            await asyncio.wait_for(gate_entered.wait(), timeout=5.0)

            mid_op = (
                await p55_api.client.get(f"/api/v1/operations/{op2_id}", headers=p55_api.headers)
            ).json()
            assert mid_op["status"] == "RUNNING"
            mid_logs = [e.get("line", "") for e in (mid_op.get("metadata", {}).get("logs") or [])]
            assert any("Simulating long download" in line for line in mid_logs)

            cancel_res = await p55_api.client.post(
                f"/api/v1/operations/{op2_id}/cancel", headers=p55_api.headers
            )
            assert cancel_res.status_code == 202

            cancelled_op: dict[str, Any] = {}
            for _ in range(200):
                cancelled_op = (
                    await p55_api.client.get(
                        f"/api/v1/operations/{op2_id}", headers=p55_api.headers
                    )
                ).json()
                if cancelled_op["status"] == "CANCELLED":
                    break
                await asyncio.sleep(0.01)
            assert cancelled_op["status"] == "CANCELLED", cancelled_op

            upg2_res = await p55_api.client.get(
                f"/api/v1/servers/{SIMPLE_SERVER_ID}/upgrades/{upgrade2_id}",
                headers=p55_api.headers,
            )
            assert upg2_res.status_code == 200
            assert upg2_res.json()["status"] == "planned"
        finally:
            p55_api.upgrade_service.execute_simple_upgrade = orig_exec


class TestFabricInstallerVersionAndFailFast:
    """Regression tests for Fabric installer version resolution and HTTP 400 fail-fast."""

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_fabric_lec_key_and_ensure_lec_resolve_real_installer_version(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from app.modules.versioning.application import modpack_upgrade_service as svc_mod
        from app.modules.versioning.infrastructure import lec_builder as lb_mod

        async def _fake_resolve_installer(**_kwargs: object) -> str:
            return "1.1.0"

        monkeypatch.setattr(svc_mod, "resolve_fabric_installer_version", _fake_resolve_installer)
        monkeypatch.setattr(lb_mod, "resolve_fabric_installer_version", _fake_resolve_installer)

        # 1. _default_target_lec_key must never default to loader version 0.16.10
        default_key = svc_mod._default_target_lec_key(
            "1.21.1", LoaderRef(id="fabric", version="0.16.10")
        )
        assert default_key == "fabric/1.21.1/0.16.10/1.0.1"
        assert not default_key.endswith("/0.16.10")

        # Passing loader_version as installer_version is guarded
        guarded_key = svc_mod._default_target_lec_key(
            "1.21.1",
            LoaderRef(id="fabric", version="0.16.10"),
            fabric_installer_version="0.16.10",
        )
        assert guarded_key == "fabric/1.21.1/0.16.10/1.0.1"

        # 2. _normalize_target_lec_key resolves 1.x installer for both None and duplicated keys
        norm_from_none = await svc_mod._normalize_target_lec_key(
            None,
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.10"),
        )
        assert norm_from_none == "fabric/1.21.1/0.16.10/1.1.0"

        norm_from_bad = await svc_mod._normalize_target_lec_key(
            "fabric/1.21.1/0.16.10/0.16.10"
        )
        assert norm_from_bad == "fabric/1.21.1/0.16.10/1.1.0"

        # 3. ensure_lec / build_fabric_lec replaces duplicated 0.16.10 installer with 1.1.0
        _settings, layout = _make_layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        store = LecStore(layout)
        seen_urls: list[str] = []

        async def _fabric_to_cas(url: str, active_cas: ArtifactCas, **_kwargs: object) -> str:
            seen_urls.append(url)
            return active_cas.put_bytes(b"PK\x03\x04fabric-launcher")

        async def _fabric_runner(_argv: list[str], cwd: str) -> int:
            root = Path(cwd)
            _write_file(root / "libraries/net/fabricmc/fabric-loader/0.16.10/loader.jar", b"lib")
            return 0

        builder = LecBuilder(
            layout,
            store=store,
            cas=cas,
            command_runner=_fabric_runner,
            download_to_cas=_fabric_to_cas,
        )
        res = await builder.ensure_lec("fabric/1.21.1/0.16.10/0.16.10")
        assert res.lec_key == "fabric/1.21.1/0.16.10/1.1.0"
        assert len(seen_urls) == 1
        assert "/v2/versions/loader/1.21.1/0.16.10/1.1.0/server/jar" in seen_urls[0]
        assert "/0.16.10/0.16.10/" not in seen_urls[0]
        assert store.is_ready("fabric/1.21.1/0.16.10/1.1.0")

    @pytest.mark.asyncio
    async def test_fabric_lec_builder_fails_fast_on_http_400_without_mirror_retries(
        self,
        tmp_path: Path,
    ) -> None:
        _settings, layout = _make_layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        store = LecStore(layout)
        attempted_urls: list[str] = []

        async def _always_400(url: str, _cas: ArtifactCas, **_kwargs: object) -> str:
            attempted_urls.append(url)
            raise DownloadError(url, 400)

        builder = LecBuilder(
            layout,
            store=store,
            cas=cas,
            download_to_cas=_always_400,
        )
        with pytest.raises(DownloadError) as exc_info:
            await builder.build_fabric_lec("1.21.1", "0.16.10", "1.0.1")

        assert exc_info.value.status == 400
        assert len(attempted_urls) == 1

    @_POSIX_ONLY
    @pytest.mark.asyncio
    async def test_fabric_lec_prewarm_uses_eula_false_and_exits_promptly(
        self,
        tmp_path: Path,
    ) -> None:
        _settings, layout = _make_layout(tmp_path)
        cas = ArtifactCas(layout.cas)
        store = LecStore(layout)
        observed_argv: list[list[str]] = []
        observed_eula: list[str] = []

        async def _fabric_to_cas(_url: str, active_cas: ArtifactCas, **_kwargs: object) -> str:
            return active_cas.put_bytes(b"PK\x03\x04fabric-launcher")

        async def _fabric_runner(argv: list[str], cwd: str) -> int:
            root = Path(cwd)
            observed_argv.append(list(argv))
            observed_eula.append((root / "eula.txt").read_text(encoding="utf-8"))
            _write_file(root / "libraries/net/fabricmc/fabric-loader/0.16.10/loader.jar", b"lib")
            _write_file(
                root / ".fabric/server/fabric-loader-server-0.16.10-minecraft-1.21.1.jar",
                b"server-launch",
            )
            return 0

        builder = LecBuilder(
            layout,
            store=store,
            cas=cas,
            command_runner=_fabric_runner,
            download_to_cas=_fabric_to_cas,
        )
        res = await builder.build_fabric_lec("1.21.1", "0.16.10", "1.1.2")

        assert observed_argv == [
            ["java", "-jar", "fabric-server-mc.1.21.1-loader.0.16.10-launcher.1.1.2.jar", "nogui"]
        ]
        assert observed_eula == ["eula=false\n"]
        assert res.lec_key == "fabric/1.21.1/0.16.10/1.1.2"
        assert (res.entry_dir / "libraries/net/fabricmc/fabric-loader/0.16.10/loader.jar").is_file()
        assert (
            res.entry_dir / ".fabric/server/fabric-loader-server-0.16.10-minecraft-1.21.1.jar"
        ).is_file()
        assert not (res.entry_dir / "eula.txt").exists()

    @pytest.mark.asyncio
    async def test_lec_prewarm_runner_surfaces_output_tail_on_timeout_and_failure(
        self,
        tmp_path: Path,
    ) -> None:
        import sys

        from app.modules.server.domain.runtime_exceptions import InstallerExecutionError
        from app.modules.versioning.infrastructure.lec_builder import _default_runner

        # 1. Timeout surfaces stdout & stderr tail
        with pytest.raises(InstallerExecutionError) as timeout_exc:
            await _default_runner(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys, time; "
                        "print('fabric-stdout-progress', flush=True); "
                        "print('fabric-stderr-wait', file=sys.stderr, flush=True); "
                        "time.sleep(5)"
                    ),
                ],
                str(tmp_path),
                timeout=0.2,
            )
        assert timeout_exc.value.timed_out is True
        assert timeout_exc.value.exit_code == -1
        assert "timed out" in str(timeout_exc.value)
        assert "fabric-stdout-progress" in str(timeout_exc.value)
        assert "fabric-stderr-wait" in str(timeout_exc.value)

        # 2. Non-zero exit surfaces stdout & stderr tail
        with pytest.raises(InstallerExecutionError) as fail_exc:
            await _default_runner(
                [
                    sys.executable,
                    "-c",
                    (
                        "import sys; "
                        "print('downloading-step', flush=True); "
                        "print('fatal-fabric-error', file=sys.stderr, flush=True); "
                        "sys.exit(2)"
                    ),
                ],
                str(tmp_path),
                timeout=5.0,
            )
        assert fail_exc.value.exit_code == 2
        assert "exited with code 2" in str(fail_exc.value)
        assert "downloading-step" in str(fail_exc.value)
        assert "fatal-fabric-error" in str(fail_exc.value)


@_POSIX_ONLY
class TestZombiePlannedDiscardAndModpackInstallCleanup:
    @pytest.mark.asyncio
    async def test_stacked_planned_upgrades_superseded_and_discard_clears_active_upgrade(
        self, p55_api: Any
    ) -> None:
        from app.modules.versioning.application.modpack_upgrade_service import (
            SQLServerUpgradeRepository,
        )

        api = p55_api
        sid = SIMPLE_SERVER_ID
        repo = SQLServerUpgradeRepository(database.session_factory)

        # Seed two stacked stale draft rows (simulating legacy zombie rows in onx.db)
        old_planned = await repo.create(
            server_id=sid,
            mode="simple",
            status="planned",
            source_mc="1.21.1",
            target_mc="1.21.4",
            source_loader_id="fabric",
            source_loader_version="0.16.10",
            target_loader_id="fabric",
            target_loader_version="0.16.10",
        )
        old_blocked = await repo.create(
            server_id=sid,
            mode="simple",
            status="blocked",
            source_mc="1.21.1",
            target_mc="1.21.4",
            source_loader_id="fabric",
            source_loader_version="0.16.10",
            target_loader_id="fabric",
            target_loader_version="0.16.10",
        )
        latest_planned = await repo.create(
            server_id=sid,
            mode="simple",
            status="planned",
            source_mc="1.21.1",
            target_mc="1.21.4",
            source_loader_id="fabric",
            source_loader_version="0.16.10",
            target_loader_id="fabric",
            target_loader_version="0.16.10",
        )

        # Discard the latest planned row via the rollback endpoint (no journal_id / no .prev)
        res = await api.client.post(
            f"/api/v1/servers/{sid}/upgrades/{latest_planned.id}/rollback",
            json={"reason": "operator discarded upgrade plan"},
            headers=api.headers,
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "cancelled"
        assert body["error_code"] == "OPERATOR_DISCARDED"
        assert body["error_code"] != "HEALTH_GATE_FAILED"
        assert "operator discarded" in (body.get("error_message") or "").lower()

        # Verify ALL stacked draft rows were closed and GET /upgrades has no active_upgrade
        list_res = await api.client.get(
            f"/api/v1/servers/{sid}/upgrades",
            headers=api.headers,
        )
        assert list_res.status_code == 200, list_res.text
        list_body = list_res.json()
        assert list_body["active_upgrade"] is None
        assert list_body["banner_active"] is False

        by_id = {item["id"]: item for item in list_body["items"]}
        for uid in (old_planned.id, old_blocked.id, latest_planned.id):
            assert by_id[uid]["status"] == "cancelled"
            assert by_id[uid]["error_code"] == "OPERATOR_DISCARDED"
            assert by_id[uid]["error_code"] != "HEALTH_GATE_FAILED"
            assert "operator discarded" in (by_id[uid]["error_message"] or "").lower()

        # Planning a new upgrade also supersedes any older stale draft rows automatically
        stale_before_plan = await repo.create(
            server_id=sid,
            mode="simple",
            status="planned",
            source_mc="1.21.1",
            target_mc="1.21.4",
            source_loader_id="fabric",
            source_loader_version="0.16.10",
            target_loader_id="fabric",
            target_loader_version="0.16.10",
        )
        plan_res = await api.client.post(
            f"/api/v1/servers/{sid}/upgrades/plan",
            json={
                "target_mc": "1.21.4",
                "target_loader_id": "paper",
                "target_loader_version": "1.21.4-100",
            },
            headers=api.headers,
        )
        assert plan_res.status_code == 201, plan_res.text
        new_plan_id = plan_res.json()["id"]
        stale_after = await repo.get(stale_before_plan.id)
        assert stale_after is not None
        assert str(stale_after.status) == "cancelled"
        assert stale_after.error_code == "OPERATOR_DISCARDED"
        assert new_plan_id != stale_before_plan.id

    @pytest.mark.asyncio
    async def test_commit_advanced_modpack_install_removes_temp_branch_after_merge_and_on_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.api.v1.routers.modpacks_upgrades import _commit_advanced_modpack_install
        from app.core.host_state import ensure_host_state_layout
        from app.modules.versioning.infrastructure.git_branches import GitBranchService
        from app.modules.versioning.infrastructure.git_merge import GitMergeService
        from app.modules.versioning.infrastructure.git_repository import GitRepositoryService

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        layout = ensure_host_state_layout()
        server_id = "srv-mp-clean"
        server_root = tmp_path / "servers" / server_id
        server_root.mkdir(parents=True, exist_ok=True)

        initial_lock = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.10"),
            base_overrides={},
            files=(),
            lec=LecRef(key="fabric/1.21.1/0.16.10/1.1.2"),
        )
        GitRepositoryService(layout).initialize(server_id, server_root, initial_lock)

        # 1. Successful install merges into main and deletes modpack-install-<id>
        updated_lock = LockfileV21(
            format=2,
            mc="1.21.1",
            loader=LoaderRef(id="fabric", version="0.16.10"),
            base_overrides={},
            files=(),
            lec=LecRef(key="fabric/1.21.1/0.16.10/1.1.2"),
        )
        sha, _warnings = _commit_advanced_modpack_install(
            layout,
            server_id=server_id,
            server_root=server_root,
            staged_pack_id="17447c87-bc7f-4e59-ab12-1608dce1d544",
            lockfile=updated_lock,
            class_b_blobs={"config/example.txt": b"hello=world\n"},
            version_label="BetterMC v1",
        )
        assert len(sha) == 40
        branch_svc = GitBranchService(layout)
        names_after_ok = [b.name for b in branch_svc.list_branches(server_id, server_root)]
        assert names_after_ok == ["main"]
        assert not (server_root / ".onx" / "worktrees" / "modpack-install-17447c87").exists()

        # 2. Failed merge still cleans up the temporary modpack-install-<id> branch & worktree
        def _boom(*_args: Any, **_kwargs: Any) -> Any:
            raise RuntimeError("simulated merge failure")

        monkeypatch.setattr(GitMergeService, "merge", _boom)
        with pytest.raises(RuntimeError, match="simulated merge failure"):
            _commit_advanced_modpack_install(
                layout,
                server_id=server_id,
                server_root=server_root,
                staged_pack_id="91878c76-3b6f-4d9b-887b-766a619f4820",
                lockfile=updated_lock,
                class_b_blobs={"config/dirty.txt": b"dirty=true\n"},
                version_label="BetterMC v2",
            )
        names_after_err = [b.name for b in branch_svc.list_branches(server_id, server_root)]
        assert names_after_err == ["main"]
        assert not (server_root / ".onx" / "worktrees" / "modpack-install-91878c76").exists()


@_POSIX_ONLY
class TestModpackCasIndexAndConcurrentDownloads:
    @pytest.mark.asyncio
    async def test_modpack_warm_cas_reuse_with_sha256_none(self, tmp_path: Path) -> None:
        from app.api.v1.routers.modpacks_upgrades import _download_modrinth_plan_files
        from app.modules.versioning.application.modpack_lockfile_builder import (
            build_lockfile_from_install_plan,
        )

        cas = ArtifactCas(tmp_path / "cas")
        blobs = {
            "mods/alpha.jar": b"alpha-mod-jar-bytes-v1",
            "mods/beta.jar": b"beta-mod-jar-bytes-v1",
            "mods/gamma.jar": b"gamma-mod-jar-bytes-v1",
        }
        expected_sha256: dict[str, str] = {}
        plan_files: list[InstallPlanFile] = []
        for relpath, raw in blobs.items():
            # Pre-populate CAS directly (no secondary index yet, simulating pre-existing blobs)
            expected_sha256[relpath] = cas.put_bytes(raw)
            plan_files.append(
                InstallPlanFile(
                    path=relpath,
                    sha1=hashlib.sha1(raw).hexdigest(),
                    sha512=hashlib.sha512(raw).hexdigest(),
                    sha256=None,  # Modrinth .mrpack never provides sha256
                    size=len(raw),
                    downloads=(f"https://cdn.modrinth.com/data/test/{relpath}",),
                )
            )

        plan = InstallPlan(
            source="modrinth",
            project_id="bettermc",
            version_id="v1",
            version_label="BetterMC",
            index_sha256="a" * 64,
            mc_version="1.21.1",
            loader_id="fabric",
            loader_version="0.16.10",
            files=tuple(plan_files),
            overrides=(),
        )

        downloader_calls = 0

        async def _should_not_download(*_args: Any, **_kwargs: Any) -> VerifiedDownloadResult:
            nonlocal downloader_calls
            downloader_calls += 1
            raise AssertionError("Downloader should not be called on warm CAS hit")

        progress_events: list[tuple[int, int, str, bool]] = []

        async def _on_progress(idx: int, total: int, fpath: str, cached: bool) -> None:
            progress_events.append((idx, total, fpath, cached))

        downloaded = await _download_modrinth_plan_files(
            plan,
            cas,
            extra_allowed_hosts=(),
            downloader=_should_not_download,
            on_progress=_on_progress,
        )

        assert downloader_calls == 0
        assert len(downloaded) == 3
        for relpath, digest in expected_sha256.items():
            assert downloaded[relpath].sha256 == digest
            assert downloaded[relpath].final_url == f"cas://sha256/{digest}"
        assert [ev[0] for ev in progress_events] == [1, 2, 3]
        assert all(ev[3] is True for ev in progress_events)

        # Lockfile builds cleanly using the CAS-resolved sha256 digests
        lockfile = build_lockfile_from_install_plan(
            plan,
            cas=cas,
            downloaded_files=downloaded,
            override_blobs={},
        )
        assert {f.path: f.sha256 for f in lockfile.files} == expected_sha256

        # Persisted secondary index works on a fresh ArtifactCas instance without re-scanning
        assert (tmp_path / "cas" / ".index" / "hash_index.json").is_file()
        cas2 = ArtifactCas(tmp_path / "cas")
        hit = cas2.lookup_by_hash(
            sha512=hashlib.sha512(blobs["mods/alpha.jar"]).hexdigest(),
            expected_size=len(blobs["mods/alpha.jar"]),
        )
        assert hit == (expected_sha256["mods/alpha.jar"], len(blobs["mods/alpha.jar"]))

    @pytest.mark.asyncio
    async def test_modpack_download_bounded_concurrency(self, tmp_path: Path) -> None:
        from app.api.v1.routers.modpacks_upgrades import _download_modrinth_plan_files

        cas = ArtifactCas(tmp_path / "cas")
        file_count = 10
        max_conc = 4
        plan_files = []
        raw_by_url: dict[str, bytes] = {}
        for i in range(file_count):
            raw = f"mod-payload-{i:02d}".encode()
            url = f"https://cdn.modrinth.com/data/test/mod-{i:02d}.jar"
            raw_by_url[url] = raw
            plan_files.append(
                InstallPlanFile(
                    path=f"mods/mod-{i:02d}.jar",
                    sha1=hashlib.sha1(raw).hexdigest(),
                    sha512=hashlib.sha512(raw).hexdigest(),
                    sha256=None,
                    size=len(raw),
                    downloads=(url,),
                )
            )

        plan = InstallPlan(
            source="modrinth",
            project_id="pack",
            version_id="v1",
            version_label="Pack",
            index_sha256="b" * 64,
            mc_version="1.21.1",
            loader_id="fabric",
            loader_version="0.16.10",
            files=tuple(plan_files),
            overrides=(),
        )

        in_flight = 0
        peak_in_flight = 0

        async def _fake_downloader(
            url: str,
            target_cas: ArtifactCas,
            **_kwargs: Any,
        ) -> VerifiedDownloadResult:
            nonlocal in_flight, peak_in_flight
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            try:
                await asyncio.sleep(0.03)
                raw = raw_by_url[url]
                sha256 = target_cas.put_bytes(raw)
                return VerifiedDownloadResult(
                    sha256=sha256,
                    sha512=hashlib.sha512(raw).hexdigest(),
                    sha1=hashlib.sha1(raw).hexdigest(),
                    size=len(raw),
                    final_url=url,
                    redirect_count=0,
                )
            finally:
                in_flight -= 1

        progress_indices: list[int] = []

        async def _on_progress(idx: int, _total: int, _fpath: str, cached: bool) -> None:
            assert cached is False
            progress_indices.append(idx)

        downloaded = await _download_modrinth_plan_files(
            plan,
            cas,
            extra_allowed_hosts=(),
            downloader=_fake_downloader,
            on_progress=_on_progress,
            max_concurrency=max_conc,
        )

        assert len(downloaded) == file_count
        assert 1 < peak_in_flight <= max_conc
        assert progress_indices == list(range(1, file_count + 1))

    @pytest.mark.asyncio
    async def test_modpack_download_cancellation_and_integrity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _install_public_dns(monkeypatch)
        from app.api.v1.routers.modpacks_upgrades import _download_modrinth_plan_files
        from app.core.exceptions import CorruptedDownloadError, UntrustedDownloadHostError
        from app.modules.versioning.infrastructure.download_allowlist import (
            download_verified_to_cas,
        )

        cas = ArtifactCas(tmp_path / "cas")
        plan_files = tuple(
            InstallPlanFile(
                path=f"mods/slow-{i}.jar",
                sha1=hashlib.sha1(f"slow-{i}".encode()).hexdigest(),
                sha512=hashlib.sha512(f"slow-{i}".encode()).hexdigest(),
                sha256=None,
                size=6,
                downloads=(f"https://cdn.modrinth.com/data/test/slow-{i}.jar",),
            )
            for i in range(6)
        )
        plan = InstallPlan(
            source="modrinth",
            project_id="pack",
            version_id="v1",
            version_label="Pack",
            index_sha256="c" * 64,
            mc_version="1.21.1",
            loader_id="fabric",
            loader_version="0.16.10",
            files=plan_files,
            overrides=(),
        )

        started = asyncio.Event()
        cancelled_count = 0

        async def _blocking_downloader(*_args: Any, **_kwargs: Any) -> VerifiedDownloadResult:
            nonlocal cancelled_count
            started.set()
            try:
                await asyncio.sleep(30.0)
            except asyncio.CancelledError:
                cancelled_count += 1
                raise
            raise AssertionError("unreachable")

        task = asyncio.create_task(
            _download_modrinth_plan_files(
                plan,
                cas,
                extra_allowed_hosts=(),
                downloader=_blocking_downloader,
                max_concurrency=4,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2.0)
        assert cancelled_count >= 1

        # Integrity: disallowed host is still rejected
        with pytest.raises(UntrustedDownloadHostError):
            await download_verified_to_cas(
                "https://evil.example.invalid/mod.jar",
                cas,
            )

        # Integrity: SHA-512 mismatch is still rejected
        class _FakeContent:
            def __init__(self, payload: bytes) -> None:
                self._buf = payload
                self._pos = 0

            async def read(self, n: int = -1) -> bytes:
                if self._pos >= len(self._buf):
                    return b""
                chunk = self._buf[self._pos : self._pos + (n if n > 0 else len(self._buf))]
                self._pos += len(chunk)
                return chunk

        class _FakeResp:
            status = 200
            headers = {"Content-Length": "7"}

            def __init__(self, payload: bytes) -> None:
                self.content = _FakeContent(payload)

            async def __aenter__(self) -> _FakeResp:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                return None

        class _FakeSession:
            def get(self, _url: str, **_kwargs: Any) -> _FakeResp:
                return _FakeResp(b"corrupt")

        with pytest.raises(CorruptedDownloadError, match="sha512 mismatch"):
            await download_verified_to_cas(
                "https://cdn.modrinth.com/data/test/bad.jar",
                cas,
                expected_sha512="0" * 128,
                client=_FakeSession(),  # type: ignore[arg-type]
            )


@pytest.mark.asyncio
async def test_unexpected_outbound_http_fails_fast_in_hermetic_suite() -> None:
    """Hermetic suite guardrail must fail fast before any provider retry sleep."""
    import time

    import aiohttp

    from tests.conftest import UnexpectedOutboundHttpError

    start = time.monotonic()
    async with aiohttp.ClientSession() as session:
        with pytest.raises(UnexpectedOutboundHttpError, match="api.modrinth.com"):
            await session.get("https://api.modrinth.com/v2/version_files")
    assert time.monotonic() - start < 1.0


@pytest.mark.asyncio
async def test_cv04_normalize_target_lec_key_resolves_latest_for_all_loaders() -> None:
    paper_res = PaperBuildResolution(
        mc_version="1.21.1",
        build_id=113,
        download_url="https://api.papermc.io/paper-1.21.1-113.jar",
        sha256="a" * 64,
        size=1024,
        java_min_major=21,
        channel="default",
    )

    with (
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_paper_build",
            new=AsyncMock(return_value=paper_res),
        ) as mock_paper,
        patch(
            "app.modules.versioning.application.modpack_upgrade_service._resolve_purpur_latest_build",
            new=AsyncMock(return_value="2345"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_forge_build",
            new=AsyncMock(return_value="1.20.1-47.4.23"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_neoforge_build",
            new=AsyncMock(return_value="21.1.72"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_quilt_loader_version",
            new=AsyncMock(return_value="0.26.4"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service._resolve_fabric_latest_loader_version",
            new=AsyncMock(return_value="0.16.9"),
        ),
        patch(
            "app.modules.versioning.application.modpack_upgrade_service.resolve_fabric_installer_version",
            new=AsyncMock(return_value="1.0.1"),
        ),
    ):
        paper_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="paper", version="latest")
        )
        assert paper_key == "paper/1.21.1/113"
        assert parse_lec_key(paper_key).version == "113"

        purpur_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="purpur", version="latest")
        )
        assert purpur_key == "purpur/1.21.1/2345"
        assert parse_lec_key(purpur_key).version == "2345"

        forge_key = await _normalize_target_lec_key(
            None, target_mc="1.20.1", target_loader=LoaderRef(id="forge", version="latest")
        )
        assert forge_key == "forge/1.20.1/47.4.23"
        assert parse_lec_key(forge_key).version == "47.4.23"

        neoforge_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="neoforge", version="latest")
        )
        assert neoforge_key == "neoforge/1.21.1/21.1.72"
        assert parse_lec_key(neoforge_key).version == "21.1.72"

        quilt_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="quilt", version="latest")
        )
        assert quilt_key == "quilt/1.21.1/0.26.4"
        assert parse_lec_key(quilt_key).version == "0.26.4"

        fabric_key = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="fabric", version="latest")
        )
        assert fabric_key == "fabric/1.21.1/0.16.9/1.0.1"
        assert parse_lec_key(fabric_key).version == "0.16.9"

        # Explicit "latest" inside pre-built target_lec_key is also resolved
        paper_from_str = await _normalize_target_lec_key("paper/1.21.1/latest")
        assert paper_from_str == "paper/1.21.1/113"

        # Concrete explicit build is preserved without extra network calls
        mock_paper.reset_mock()
        concrete_paper = await _normalize_target_lec_key(
            None, target_mc="1.21.1", target_loader=LoaderRef(id="paper", version="99")
        )
        assert concrete_paper == "paper/1.21.1/99"
        mock_paper.assert_not_awaited()


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_cv05_forge_to_fabric_materializes_server_jar_without_existing_root_jar(
    tmp_path: Path,
) -> None:
    settings = AppSettings(host_state_dir=str(tmp_path / "host-state"))
    layout = ensure_host_state_layout(settings)
    cas = ArtifactCas(layout.cas)
    lec_store = LecStore(layout)

    service = ModpackUpgradeService(
        layout,
        session_factory=database.session_factory,
        cas=cas,
        lec_store=lec_store,
    )

    # Forge source lockfile has NO root *.jar (uses argfile unix_args.txt)
    current_lockfile = LockfileV21(
        format=2,
        mc="1.20.1",
        loader=LoaderRef(id="forge", version="47.3.0"),
        base_overrides={},
        files=(),
    )
    matrix = CompatibilityMatrix(
        source_mc="1.20.1",
        target_mc="1.21.1",
        source_loader=LoaderRef(id="forge", version="47.3.0"),
        target_loader=LoaderRef(id="fabric", version="0.16.9"),
        entries=(),
    )
    fake_jar_entry = LockfileFile(
        path="server.jar",
        sha256="b" * 64,
        size=2048,
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )

    with patch.object(
        service,
        "_ensure_target_server_jar",
        new=AsyncMock(return_value=fake_jar_entry),
    ) as mock_ensure_jar:
        target_files, _ = await service._ensure_cas_and_lec(
            matrix=matrix,
            current_lockfile=current_lockfile,
            target_lec_key=None,
            extra_allowed_hosts=(),
            target_mc="1.21.1",
            target_loader=LoaderRef(id="fabric", version="0.16.9"),
        )
        mock_ensure_jar.assert_awaited_once()
        assert any(f.path == "server.jar" for f in target_files)


@pytest.mark.parametrize("restore_class_d", [True, False], ids=["live", "branch"])
def test_mp03_merge_modpack_server_properties_preserves_operator_values(
    tmp_path: Path, restore_class_d: bool
) -> None:
    server_root = tmp_path / "simple-srv"
    server_root.mkdir(parents=True, exist_ok=True)
    (server_root / "server.properties").write_text(
        "\n".join(
            [
                "server-port=25577",
                "rcon.port=25588",
                "rcon.password=panel-secret",
                "enable-rcon=true",
                "query.port=25577",
                "server-ip=0.0.0.0",
                "management-server-port=25599",
                "motd=Edited modpack MOTD",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    incoming = (
        "\n".join(
            [
                "server-port=25565",
                "rcon.port=25575",
                "rcon.password=modpack-clobber",
                "enable-rcon=false",
                "query.port=25565",
                "server-ip=127.0.0.1",
                "management-server-port=12345",
                "motd=Overridden by the archive",
                "level-type=minecraft:flat",
                "enable-command-block=true",
                "max-tick-time=120000",
            ]
        )
        + "\n"
    ).encode("utf-8")

    merged = _merge_modpack_server_properties(
        server_root, incoming, restore_class_d=restore_class_d
    )
    merged_text = merged.decode("utf-8")
    merged_map = dict(
        line.split("=", 1)
        for line in merged_text.splitlines()
        if line and not line.startswith("#") and "=" in line
    )

    assert merged_map["motd"] == "Edited modpack MOTD"
    class_d = {
        "server-port": "25577",
        "rcon.port": "25588",
        "rcon.password": "panel-secret",
        "enable-rcon": "true",
        "query.port": "25577",
        "server-ip": "0.0.0.0",
        "management-server-port": "25599",
    }
    assert {key: merged_map[key] for key in class_d if key in merged_map} == (
        class_d if restore_class_d else {}
    )

    # Non-Class-D modpack properties MUST still apply
    assert merged_map["level-type"] == "minecraft:flat"
    assert merged_map["enable-command-block"] == "true"
    assert merged_map["max-tick-time"] == "120000"


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp04_advanced_install_modpack_branch_none_enforces_main_protection(
    tmp_path: Path,
) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    server_root = tmp_path / "adv-srv"
    server_root.mkdir(parents=True, exist_ok=True)

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"mp04-{server_id}",
            server_type="fabric",
            minecraft_version="1.21.1",
            status="stopped",
            mode="advanced",
            root_path=str(server_root),
        )
        session.add(srv)
        await session.commit()

    guard_mock = AsyncMock(side_effect=ConflictError("main branch is protected"))
    with (
        patch(
            "app.api.v1.routers.modpacks_upgrades._enforce_main_branch_protection",
            guard_mock,
        ),
        pytest.raises(ConflictError, match="main branch is protected"),
    ):
        await install_modpack(
            server_id=server_id,
            body=ModpackInstallRequest(staged_pack_id="staged-1", branch=None),
            response=MagicMock(),
            event_bus=EventBus(),
            upgrade_service=MagicMock(),
            lec_store=MagicMock(),
            lec_builder=MagicMock(),
            current_user={"user_id": "tester"},
        )
    guard_mock.assert_awaited_once_with(server_id)


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_mp06_simple_install_modpack_rejects_running_server_without_mutation(
    tmp_path: Path,
) -> None:
    server_id = f"srv-{uuid.uuid4().hex[:8]}"
    server_root = tmp_path / "simple-running"
    (server_root / "mods").mkdir(parents=True, exist_ok=True)
    sentinel_mod = server_root / "mods" / "existing.jar"
    sentinel_mod.write_bytes(b"existing-mod-bytes")
    sentinel_props = server_root / "server.properties"
    sentinel_props.write_text("server-port=25565\n", encoding="utf-8")

    async with database.session_factory() as session:
        srv = ServerModel(
            id=server_id,
            name=f"mp06-{server_id}",
            server_type="fabric",
            minecraft_version="1.21.1",
            status="running",
            mode="simple",
            root_path=str(server_root),
        )
        session.add(srv)
        await session.commit()

    with pytest.raises(ConflictError, match="running"):
        await install_modpack(
            server_id=server_id,
            body=ModpackInstallRequest(staged_pack_id="staged-1", branch=None),
            response=MagicMock(),
            event_bus=EventBus(),
            upgrade_service=MagicMock(),
            lec_store=MagicMock(),
            lec_builder=MagicMock(),
            current_user={"user_id": "tester"},
        )

    assert sentinel_mod.read_bytes() == b"existing-mod-bytes"
    assert sentinel_props.read_text(encoding="utf-8") == "server-port=25565\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("src_loader", "src_mc", "src_ver", "tgt_loader", "tgt_mc", "passed_ver", "expected_ver"),
    [
        # Live bug: Purpur 1.21.1 build 2329 carried over to 1.21.11 -> HTTP 404
        ("purpur", "1.21.1", "2329", "purpur", "1.21.11", "2329", "2568"),
        ("purpur", "1.21.1", "2329", "purpur", "1.21.11", "latest", "2568"),
        # Paper cross-MC non-inheritance
        ("paper", "1.21.1", "130", "paper", "1.21.4", "130", "220"),
        ("paper", "1.21.1", "130", "paper", "1.21.4", "latest", "220"),
        # Forge -> NeoForge cross-loader & cross-MC non-inheritance
        ("forge", "1.20.1", "47.3.0", "neoforge", "1.21.1", "47.3.0", "21.1.72"),
        ("forge", "1.20.1", "47.3.0", "neoforge", "1.21.1", "latest", "21.1.72"),
    ],
)
async def test_plan_upgrade_never_carries_over_source_loader_build_across_mc_or_loader(
    tmp_path: Path,
    src_loader: str,
    src_mc: str,
    src_ver: str,
    tgt_loader: str,
    tgt_mc: str,
    passed_ver: str,
    expected_ver: str,
) -> None:
    from app.modules.versioning.application import modpack_upgrade_service as svc_mod
    from app.modules.versioning.application.modpack_upgrade_service import ModpackUpgradeService

    created_payload: dict[str, Any] = {}

    class _FakeRepo:
        async def list_for_server(self, _server_id: str) -> list[Any]:
            return []

        async def create(self, **kwargs: Any) -> Any:
            created_payload.update(kwargs)
            return MagicMock(**kwargs)

    class _FakeModrinth:
        async def identify_hashes(self, _hashes: list[str]) -> dict[str, Any]:
            return {}

    service = ModpackUpgradeService(
        layout=MagicMock(),
        session_factory=MagicMock(),
        upgrade_repo=_FakeRepo(),  # type: ignore[arg-type]
        cas=MagicMock(),
        lockfile_service=MagicMock(),
        lec_store=MagicMock(),
        lec_builder=MagicMock(),
        modrinth_client=_FakeModrinth(),  # type: ignore[arg-type]
    )

    source_lockfile = LockfileV21(
        format=2,
        mc=src_mc,
        loader=LoaderRef(id=src_loader, version=src_ver),
        base_overrides={},
        files=(),
    )

    resolve_mock = AsyncMock(return_value=expected_ver)
    with patch.object(svc_mod, "_resolve_latest_loader_version", resolve_mock):
        _row, matrix = await service.plan_upgrade(
            "srv-cross-mc",
            target_mc=tgt_mc,
            target_loader=LoaderRef(id=tgt_loader, version=passed_ver),
            current_lockfile=source_lockfile,
            mode="simple",
            server_root=tmp_path,
        )

    resolve_mock.assert_awaited_once_with(tgt_loader, tgt_mc)
    assert created_payload["target_loader_version"] == expected_ver
    assert created_payload["target_lec_key"] == f"{tgt_loader}/{tgt_mc}/{expected_ver}"
    assert matrix.target_loader.version == expected_ver
    assert matrix.target_loader.version != src_ver


_SIMPLE = f"/api/v1/servers/{SIMPLE_SERVER_ID}"


_ADVANCED = f"/api/v1/servers/{ADV_SERVER_ID}"


_INSTALL_STEPS = [
    "PREPARE_PLAN",
    "DOWNLOAD_MODS",
    "FILTER_AND_RESCUE",
    "PREPARE_LOADER",
    "APPLY_AND_COMMIT",
    "FINALIZE",
]


_KEEP = "mods/keep.jar"


_EXCLUDE = "mods/exclude.jar"


_PAYLOAD = b"test-mod-bytes"


_OVERRIDE = "config/pack.toml"


class _Events(EventHandler):
    def __init__(self, bus: EventBus, *types: type[DomainEvent]) -> None:
        self.events: list[DomainEvent] = []
        for event_type in types:
            bus.subscribe(event_type.__name__, self)

    async def handle(self, event: DomainEvent) -> None:
        self.events.append(event)


async def _stage_pack(api: Any, name: str, archive: bytes) -> str:
    response = await api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        files={"file": (name, archive, "application/zip")},
        headers=api.headers,
    )
    assert response.status_code == 200, response.text
    return response.json()["staged_pack_id"]


async def _upgrade_row(upgrade_id: str) -> ServerUpgradeModel:
    async with database.session_factory() as session:
        row = await session.get(ServerUpgradeModel, upgrade_id)
        assert row is not None
        return row


def _use_offline_core_jar(api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    payload = b"offline-server-core"
    entry = LockfileFile(
        path="server.jar",
        sha256=api.cas.put_bytes(payload),
        size=len(payload),
        optional=False,
        env_server=EnvServer.REQUIRED,
        origin=Origin.USER,
    )

    async def resolve_core_jar(**_kwargs: Any) -> LockfileFile:
        return entry

    monkeypatch.setattr(api.upgrade_service, "_ensure_target_server_jar", resolve_core_jar)


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["modrinth", "curseforge"])
async def test_install_reports_ordered_normalized_steps_and_byte_transfers(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    api = p55_api
    _use_offline_core_jar(api, monkeypatch)
    events = _Events(api.event_bus, OperationStepEvent)
    overrides = {_OVERRIDE: b"pack_enabled = true\n"}
    excluded_payload = b"different-file-that-must-not-be-fetched"
    excluded_url = "https://edge.forgecdn.net/files/1/3/exclude.jar"
    if source == "curseforge":
        monkeypatch.setenv("ONX_CURSEFORGE_API_KEY", "offline-fixture")
        metadata = [
            _cf_meta(100, "keep.jar", _PAYLOAD),
            _cf_meta(101, "exclude.jar", excluded_payload, download_url=excluded_url),
        ]
        cf_session = _CfSession([_CfResponse(200, {"data": metadata})])
        monkeypatch.setattr(
            router,
            "parse_curseforge_zip",
            partial(
                curseforge_adapter.parse_curseforge_zip,
                cf_http_client=cf_session,
                modrinth_client=api.fake_modrinth,
            ),
        )
        archive = _make_cf_zip_bytes(
            files=[
                {"projectID": 500, "fileID": file_id, "required": True}
                for file_id in (100, 101)
            ],
            overrides=overrides,
        )
        name, url = "pack.zip", CF_CDN
    else:
        archive = _make_mrpack_bytes(
            files=[
                _mrpack_entry(_KEEP, _PAYLOAD),
                _mrpack_entry(_EXCLUDE, excluded_payload),
            ],
            overrides=overrides,
        )
        name, url = "pack.mrpack", MODRINTH_CDN

    api.download_map[url] = _PAYLOAD
    original_download = api.upgrade_service._download_to_cas
    partial_bytes = len(_PAYLOAD) // 2
    ticks = count(start=1)
    monkeypatch.setattr(transfer_telemetry, "monotonic", lambda: next(ticks) * 0.5)

    async def stream(
        requested_url: str, cas: Any, *, on_progress: Any, **kwargs: Any
    ) -> VerifiedDownloadResult:
        assert requested_url == url
        await on_progress(partial_bytes, len(_PAYLOAD))
        await on_progress(len(_PAYLOAD), len(_PAYLOAD))
        return await original_download(requested_url, cas, **kwargs)

    async def no_loader_build(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("This install does not request or require a loader build")

    async def no_catalog_matches(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(reconcile_plugins, "batch_enrich_modrinth_metadata", no_catalog_matches)

    if source == "curseforge":
        monkeypatch.setattr(curseforge_adapter, "download_verified_to_cas", stream)
    else:
        monkeypatch.setattr(api.upgrade_service, "_download_to_cas", stream)
    await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")
    monkeypatch.setattr(api.lec_builder, "ensure_lec", no_loader_build)
    pack_id = await _stage_pack(api, name, archive)
    response = await api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": True, "excluded_paths": [_EXCLUDE]},
        headers=api.headers,
    )
    assert response.status_code == 202, response.text
    op_id = response.json()["operation_id"]
    row = await _wait_for_operation(op_id)
    assert row.status == OperationStatus.COMPLETED, row.error_message
    op = await get_operation_service(api.event_bus).get_operation(op_id)
    assert [step.step_id for step in op.steps] == _INSTALL_STEPS
    assert op.get_step("PREPARE_LOADER").status == StepStatus.SKIPPED

    steps = [
        e for e in events.events if isinstance(e, OperationStepEvent) and e.operation_id == op_id
    ]
    assert list(dict.fromkeys(e.step_id for e in steps)) == _INSTALL_STEPS
    assert [e.step_id for e in steps if e.status in ("COMPLETED", "SKIPPED")] == _INSTALL_STEPS
    for step_id in _INSTALL_STEPS:
        readings = [e.progress for e in steps if e.step_id == step_id and e.progress is not None]
        assert all(0 <= value <= 1 for value in readings)
        if step_id != "PREPARE_LOADER":
            assert readings and readings[-1] == 1
        assert readings == sorted(readings)
    samples = [
        e for e in steps if e.step_id == "DOWNLOAD_MODS" and "bytes_done" in e.context
    ]
    assert any(
        sample.progress == pytest.approx(partial_bytes / len(_PAYLOAD))
        and sample.context["bytes_done"] == partial_bytes
        and sample.context["completed_files"] == 0
        and sample.context["current_file"] == _KEEP
        and sample.context["speed_bps"] > 0
        for sample in samples
    )
    assert {
        key: samples[-1].context[key]
        for key in ("completed_files", "total_files", "cached_files", "bytes_done", "bytes_total")
    } == {
        "completed_files": 1,
        "total_files": 1,
        "cached_files": 0,
        "bytes_done": len(_PAYLOAD),
        "bytes_total": len(_PAYLOAD),
    }
    assert (api.simple_root / _KEEP).read_bytes() == _PAYLOAD
    assert not (api.simple_root / _EXCLUDE).exists()
    assert (api.simple_root / _OVERRIDE).read_bytes() == overrides[_OVERRIDE]
    lockfile = LockfileService(api.layout).read(SIMPLE_SERVER_ID)
    assert lockfile is not None
    assert {entry.path for entry in lockfile.files} == {_KEEP, "server.jar"}

    replay = await api.client.post(
        f"{_SIMPLE}/modpacks/install", json={"staged_pack_id": pack_id}, headers=api.headers
    )
    assert replay.status_code == 409, replay.text


@_POSIX_ONLY
@pytest.mark.asyncio
async def test_exhausted_modpack_download_fails_operation_and_cancels_sibling(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_public_dns(monkeypatch)
    sibling_started = asyncio.Event()
    sibling_cancelled = asyncio.Event()
    stalled_url = f"{MODRINTH_CDN}?stalled"
    mirror_url = f"{MODRINTH_CDN}?mirror"

    class Stream:
        def __init__(self, url: str) -> None:
            self.status = 200
            self.headers: dict[str, str] = {}
            self.content = self
            self.url = url

        async def __aenter__(self) -> Stream:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            if self.url == MODRINTH_CDN:
                sibling_cancelled.set()

        async def read(self, _size: int) -> bytes:
            if self.url == MODRINTH_CDN:
                sibling_started.set()
            else:
                await sibling_started.wait()
            await asyncio.Event().wait()
            raise AssertionError("stream should be interrupted")

    async def download(url: str, cas: ArtifactCas, **options: Any) -> VerifiedDownloadResult:
        if url == MODRINTH_CDN:
            # Give the sibling a chunk wait longer than both failed mirrors.
            async with Stream(url) as stream:
                await stream.read(65536)
            raise AssertionError("sibling should be cancelled")
        assert options["fallback_urls"] == (mirror_url,)
        return await download_allowlist.download_verified_to_cas(
            url, cas, client=SimpleNamespace(get=lambda url, **_kwargs: Stream(url)),
            max_retries=1, **options,
        )

    monkeypatch.setattr(p55_api.upgrade_service, "_download_to_cas", download)
    monkeypatch.setattr(download_allowlist, "_READ_TIMEOUT", 0.01)
    pack_id = await _stage_pack(
        p55_api,
        "pack.mrpack",
        _make_mrpack_bytes(files=[
            {**_mrpack_entry(_KEEP, _PAYLOAD), "downloads": [stalled_url, mirror_url]},
            _mrpack_entry("mods/sibling.jar", b"a different file"),
        ]),
    )
    response = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": True},
        headers=p55_api.headers,
    )
    assert response.status_code == 202, response.text
    op_id = response.json()["operation_id"]
    row = await _wait_for_operation(op_id, timeout=2)
    assert row.status == OperationStatus.FAILED
    assert row.error_message == (
        "Could not finish downloading file.jar — the connection timed out or stalled. Try again."
    )
    assert not list((p55_api.upgrade_service._cas.root / ".tmp").glob("*.part"))
    assert sibling_cancelled.is_set()
    operation = await get_operation_service(p55_api.event_bus).get_operation(op_id)
    assert operation.get_step("DOWNLOAD_MODS").status == StepStatus.FAILED
    assert operation.get_step("APPLY_AND_COMMIT").status == StepStatus.PENDING
    assert (await _upgrade_row(pack_id)).status == "failed"


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("disconnect", [True, False], ids=["disconnect", "explicit-cancel"])
async def test_install_interruption_releases_the_server_before_live_writes(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, disconnect: bool
) -> None:
    api = p55_api
    started = asyncio.Event()
    never = asyncio.Event()

    async def paused_download(*_args: Any, **_kwargs: Any) -> VerifiedDownloadResult:
        started.set()
        await never.wait()
        raise AssertionError("The downloader should be cancelled before it can return")

    monkeypatch.setattr(api.upgrade_service, "_download_to_cas", paused_download)
    pack_id = await _stage_pack(
        api,
        "pack.mrpack",
        _make_mrpack_bytes(files=[_mrpack_entry(_KEEP, _PAYLOAD)], overrides={_OVERRIDE: b"x=1\n"}),
    )
    request = asyncio.create_task(api.client.post(
        f"{_SIMPLE}/modpacks/install",
        json={"staged_pack_id": pack_id, "async_mode": not disconnect},
        headers=api.headers,
    ))
    try:
        async with asyncio.timeout(5):
            await started.wait()
            applying = await _upgrade_row(pack_id)
            assert applying.status == "applying"
            op_id = applying.operation_id
            assert op_id
            svc = get_operation_service(api.event_bus)
            worker = svc.executor.get_task(str(op_id))
            assert worker is not None
            if disconnect:
                request.cancel()
                with suppress(asyncio.CancelledError):
                    await request
            else:
                accepted = await request
                assert accepted.status_code == 202, accepted.text
                assert accepted.json()["operation_id"] == op_id
                response = await api.client.post(
                    f"/api/v1/operations/{op_id}/cancel", headers=api.headers
                )
                assert response.status_code == 202, response.text
            with suppress(asyncio.CancelledError):
                await worker
    finally:
        if not request.done():
            request.cancel()
            with suppress(asyncio.CancelledError):
                await request

    op = await svc.get_operation(str(op_id))
    assert op.status == (OperationStatus.FAILED if disconnect else OperationStatus.CANCELLED)
    if disconnect:
        assert op.failure_code == "CLIENT_DISCONNECTED"
    assert not svc.executor.has_live_task(str(op_id))
    assert (await _upgrade_row(pack_id)).status != "applying"
    assert not (api.simple_root / _KEEP).exists()
    assert not (api.simple_root / _OVERRIDE).exists()


async def _seed_stale_plugin(plugin_id: str) -> None:
    async with database.session_factory() as session:
        session.add(PluginModel(
            id=plugin_id, server_id=ADV_SERVER_ID, name="Stale mod", version="0.1",
            filename="missing.jar", project_type="mod", loader="fabric",
        ))
        await session.commit()


async def _assert_plugin_removed(plugin_id: str) -> None:
    async with database.session_factory() as session:
        assert await session.get(PluginModel, plugin_id) is None


@_POSIX_ONLY
@pytest.mark.asyncio
@pytest.mark.parametrize("asynchronous", [False, True], ids=["legacy-sync", "async"])
async def test_prepare_and_rollback_track_operations_around_advanced_live_apply(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, asynchronous: bool
) -> None:
    api = p55_api
    _use_offline_core_jar(api, monkeypatch)
    svc = get_operation_service(api.event_bus)
    lec_key = "fabric/1.21.1/0.16.5/1.0.1"
    await api.lec_builder.ensure_lec(lec_key)
    baseline = LockfileV21(
        format=2, mc="1.20.4", loader=LoaderRef(id="fabric", version="0.16.0"),
        files=(), base_overrides={},
    )
    GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, baseline)
    LockfileService(api.layout).write(ADV_SERVER_ID, baseline)
    plan = await api.client.post(
        f"{_ADVANCED}/upgrades/plan",
        json={
            "target_mc": "1.21.1",
            "target_loader_id": "fabric",
            "target_loader_version": "0.16.5",
            "target_lec_key": lec_key,
        },
        headers=api.headers,
    )
    assert plan.status_code == 201, plan.text
    upg_id = plan.json()["id"]
    path = f"{_ADVANCED}/upgrades/{upg_id}"
    options = {"async_mode": True, "timeout_seconds": 1200} if asynchronous else {}
    prepare = await api.client.post(
        f"{path}/prepare-test", json={"target_slug": "wave2", "start_test": True, **options},
        headers=api.headers,
    )
    assert prepare.status_code == (202 if asynchronous else 200), prepare.text
    if asynchronous:
        prepare_id = prepare.json()["operation_id"]
        assert (await _wait_for_operation(prepare_id)).status == OperationStatus.COMPLETED
    else:
        assert prepare.json()["upgrade"]["status"] == "testing"
        assert prepare.json()["runtime"]["branch_name"] == "upgrade-wave2"
        operations = await svc.list_operations(target_type="server", target_id=ADV_SERVER_ID)
        (prepare_id,) = [op.id for op in operations if op.type == "PREPARE_UPGRADE_TEST"]
    prepared = await svc.get_operation(prepare_id)
    assert prepared.type == "PREPARE_UPGRADE_TEST"
    assert prepared.status == OperationStatus.COMPLETED
    assert prepared.timeout_seconds == (1200 if asynchronous else 900)
    assert await svc.executor.wait_for_task(prepare_id, timeout_seconds=5)
    assert (await _upgrade_row(upg_id)).status == "testing"

    original_backup = api.backup.create_pinned_backup
    observed_backup_step: list[str | None] = []
    entered_backup = asyncio.Event()
    release_backup = asyncio.Event()

    async def observe_backup(*args: Any, **kwargs: Any) -> str:
        applying = await _upgrade_row(upg_id)
        assert applying.status == "applying"
        op = await svc.get_operation(str(applying.operation_id))
        observed_backup_step.append(op.current_step_id)
        entered_backup.set()
        await release_backup.wait()
        return await original_backup(*args, **kwargs)

    monkeypatch.setattr(api.backup, "create_pinned_backup", observe_backup)
    await _seed_stale_plugin("stale-before-apply")
    apply = await api.client.post(f"{path}/apply", json={"async_mode": True}, headers=api.headers)
    assert apply.status_code == 202, apply.text
    try:
        await asyncio.wait_for(entered_backup.wait(), timeout=5)
        concurrent_apply = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
        assert concurrent_apply.status_code == 409, concurrent_apply.text
        concurrent_rollback = await api.client.post(
            f"{path}/rollback", json={}, headers=api.headers,
        )
        assert concurrent_rollback.status_code == 409, concurrent_rollback.text
    finally:
        release_backup.set()
    applied = await _wait_for_operation(apply.json()["operation_id"])
    assert applied.status == OperationStatus.COMPLETED, applied.error_message
    # Apply carried no explicit timeout and the server has no startup override:
    # max(900, effective 600 + 300) == 900.
    assert applied.timeout_seconds == 900
    assert await svc.executor.wait_for_task(applied.id, timeout_seconds=5)
    assert observed_backup_step == ["BACKUP_AND_MERGE"]
    assert (await _upgrade_row(upg_id)).status == "confirmed"
    await _assert_plugin_removed("stale-before-apply")

    repeated_apply = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
    assert repeated_apply.status_code == 409, repeated_apply.text

    original_ready = api.runtime.ready
    readiness_probes: list[bool] = []

    def observe_readiness() -> bool:
        ready = bool(original_ready())
        readiness_probes.append(ready)
        return ready

    monkeypatch.setattr(api.runtime, "ready", observe_readiness)
    await _seed_stale_plugin("stale-before-rollback")
    rollback = await api.client.post(
        f"{path}/rollback",
        json={"run_health_gate": True, **options} if asynchronous else {},
        headers=api.headers,
    )
    assert rollback.status_code == (202 if asynchronous else 200), rollback.text
    if not asynchronous:
        assert rollback.json()["status"] == "rolled_back"
    rollback_id = rollback.json()["operation_id"]
    assert rollback_id and rollback_id != apply.json()["operation_id"]
    rolled_back = await _wait_for_operation(rollback_id)
    assert rolled_back.status == OperationStatus.COMPLETED, rolled_back.error_message
    op = await svc.get_operation(rollback_id)
    assert op.type == "ROLLBACK_UPGRADE"
    assert op.timeout_seconds == (1200 if asynchronous else 900)
    health = op.get_step("HEALTH_GATE")
    assert health is not None
    assert health.status == (
        StepStatus.COMPLETED if asynchronous else StepStatus.SKIPPED
    )
    assert readiness_probes == ([True] if asynchronous else [])
    assert (await _upgrade_row(upg_id)).status == "rolled_back"
    restored_lockfile = LockfileService(api.layout).read(ADV_SERVER_ID)
    assert restored_lockfile is not None and restored_lockfile.mc == baseline.mc
    await _assert_plugin_removed("stale-before-rollback")
    assert await svc.executor.wait_for_task(rollback_id, timeout_seconds=5)
    after_rollback = await api.client.post(f"{path}/apply", json={}, headers=api.headers)
    assert after_rollback.status_code == 409, after_rollback.text


@pytest.mark.parametrize("path", ["../mods/keep.jar", "/mods/keep.jar", "mods/../keep.jar"])
def test_install_rejects_unsafe_exclusions(path: str) -> None:
    with pytest.raises(PydanticValidationError, match="excluded_paths"):
        ModpackInstallRequest(staged_pack_id="test", excluded_paths=[path])


@pytest.mark.asyncio
async def test_loader_subprocess_emits_log_before_exiting(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = asyncio.StreamReader()
    finish = asyncio.Event()
    logs: list[str] = []

    async def wait() -> int:
        stream.feed_data(b"Preparing runtime libraries\n")
        await finish.wait()
        stream.feed_data(b"Runtime libraries ready")
        stream.feed_eof()
        return 0

    async def launch(*_args: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(stdout=stream, wait=wait)

    async def log(line: str) -> None:
        logs.append(line)
        finish.set()

    monkeypatch.setattr(lec_builder.asyncio, "create_subprocess_exec", launch)
    await lec_builder._default_runner(["offline-installer"], ".", timeout=2, on_log=log)
    assert logs == ["Preparing runtime libraries", "Runtime libraries ready"]


def _make_runtime_layout(tmp_path: Path) -> HostStateLayout:
    return ensure_host_state_layout(AppSettings(host_state_dir=str(tmp_path / "host_state")))


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_mp21_curseforge_modrinth_outage_resilience_and_override_filter(
    tmp_path: Path,
) -> None:
    from app.api.v1.routers.modpacks_upgrades import _filter_downloaded_client_only_jars

    # 1. Modrinth lookup raising RuntimeError during CurseForge inspect/download must not crash
    failing_modrinth = MagicMock()
    failing_modrinth.classify_client_only_jars_by_sha512 = AsyncMock(
        side_effect=RuntimeError("Modrinth 503 Service Unavailable")
    )

    cf_zip_path = tmp_path / "cf_pack.zip"
    manifest = {
        "minecraft": {
            "version": "1.21.1",
            "modLoaders": [{"id": "fabric-0.16.10", "primary": True}],
        },
        "manifestType": "minecraftModpack",
        "manifestVersion": 1,
        "name": "CF Pack",
        "version": "1.0.0",
        "overrides": "overrides",
        "files": [],
    }
    cf_zip_path.write_bytes(
        make_jar_bytes(
            {
                "manifest.json": json.dumps(manifest).encode("utf-8"),
                "overrides/mods/client-hud.jar": make_jar_bytes(
                    {"fabric.mod.json": b'{"schemaVersion":1,"id":"hud","environment":"both"}'}
                ),
            }
        )
    )
    plan, _ = await parse_curseforge_zip(
        cf_zip_path,
        api_key="dummy-key",
        modrinth_client=failing_modrinth,
    )
    assert "modrinth_client_filter_unavailable" in plan.warnings

    # 2. Download path populates skipped_client_entries when Modrinth marks client-only
    cas = ArtifactCas(tmp_path / "cas")
    jar_data = make_jar_bytes(
        {
            "fabric.mod.json": json.dumps(
                {"schemaVersion": 1, "id": "iris", "environment": "client"}
            ).encode()
        }
    )
    sha256 = cas.put_bytes(jar_data)
    sha512 = hashlib.sha512(jar_data).hexdigest()
    sha1 = hashlib.sha1(jar_data).hexdigest()

    cf_plan = InstallPlan(
        source="curseforge",
        project_id="1",
        version_id="1",
        version_label="CF Test",
        index_sha256="d" * 64,
        mc_version="1.21.1",
        loader_id="fabric",
        loader_version="0.16.10",
        files=(
            InstallPlanFile(
                path="mods/iris.jar",
                sha1=sha1,
                sha512=sha512,
                sha256=sha256,
                size=len(jar_data),
                downloads=("https://edge.forgecdn.net/files/1/iris.jar",),
                env_server="required",
                optional=False,
            ),
        ),
        overrides=(),
    )
    cf_modrinth = MagicMock()
    cf_modrinth.classify_client_only_jars_by_sha512 = AsyncMock(
        return_value=({sha512}, {}, {})
    )
    updated_plan, _ = await download_curseforge_plan_files(
        cf_plan, cas, modrinth_client=cf_modrinth
    )
    assert len(updated_plan.files) == 0
    assert any(e.path == "mods/iris.jar" for e in updated_plan.skipped_client_entries)
    assert any(w.startswith("client_heavy_modpack_detected:") for w in updated_plan.warnings)

    # 3. _filter_downloaded_client_only_jars filters client-only JAR in overrides/mods/
    override_jar = make_jar_bytes(
        {
            "fabric.mod.json": json.dumps(
                {"schemaVersion": 1, "id": "sodium", "environment": "client"}
            ).encode()
        }
    )
    ov_plan = InstallPlan(
        source="curseforge",
        project_id="1",
        version_id="1",
        version_label="Override Filter",
        index_sha256="e" * 64,
        mc_version="1.21.1",
        loader_id="fabric",
        loader_version="0.16.10",
        files=(),
        overrides=(
            InstallPlanOverride(
                path="mods/sodium-override.jar",
                archive_path="overrides/mods/sodium-override.jar",
                source_layer="overrides",
                classification="A-JAR",
                sha256=hashlib.sha256(override_jar).hexdigest(),
                sha512=hashlib.sha512(override_jar).hexdigest(),
                sha1=hashlib.sha1(override_jar).hexdigest(),
                size=len(override_jar),
            ),
        ),
    )
    ov_blobs = {"mods/sodium-override.jar": override_jar}
    filtered_plan, dropped = _filter_downloaded_client_only_jars(
        ov_plan, cas, {}, ov_blobs
    )
    assert "mods/sodium-override.jar" in dropped
    assert "mods/sodium-override.jar" not in ov_blobs
    assert len(filtered_plan.overrides) == 0
    assert any(e.path == "mods/sodium-override.jar" for e in filtered_plan.skipped_client_entries)


def test_cv12_mp22_staging_ttl_gc_and_bounded_zip_default(tmp_path: Path) -> None:
    assert AppSettings().import_max_zip_size_mb == 1024

    hs_root = tmp_path / "host_state"
    old_pack = hs_root / "staging" / "modpacks" / "srv1" / "pack-old"
    active_pack = hs_root / "staging" / "modpacks" / "srv1" / "pack-active"
    old_upg = hs_root / "staging" / "upgrades" / "srv1" / "upg-old"
    fresh_upg = hs_root / "staging" / "upgrades" / "srv1" / "upg-fresh"
    for d in (old_pack, active_pack, old_upg, fresh_upg):
        d.mkdir(parents=True)
        (d / "marker.txt").write_text("ok", encoding="utf-8")

    old_ts = datetime.now(UTC).timestamp() - (48 * 3600)
    os.utime(old_pack, (old_ts, old_ts))
    os.utime(active_pack, (old_ts, old_ts))
    os.utime(old_upg, (old_ts, old_ts))

    deleted = cleanup_old_staging_directories(
        staging_root=tmp_path / "imports",
        max_age_seconds=24 * 3600,
        host_state_root=hs_root,
        active_ids={"pack-active"},
    )
    assert deleted == 2
    assert not old_pack.exists()
    assert not old_upg.exists()
    assert active_pack.exists()
    assert fresh_upg.exists()


@pytest.mark.asyncio
async def test_cv12_cleanup_ephemeral_upgrade_branch_respects_in_place_guard(
    tmp_path: Path,
) -> None:
    layout = _make_runtime_layout(tmp_path)
    git_branch_svc = MagicMock()
    git_branch_svc.delete_branch = MagicMock()
    branch_rt_svc = MagicMock()
    branch_rt_svc.stop_branch_runtime = AsyncMock()

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=MagicMock(),
        git_branch_service=git_branch_svc,
        branch_runtime_service=branch_rt_svc,
    )

    # 1. in_place=True user branch MUST NEVER be deleted even if named upgrade-*
    in_place_upg = SimpleNamespace(
        upgrade_branch="upgrade-custom",
        matrix_json={"branch_policy": {"in_place": True}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, in_place_upg)
    git_branch_svc.delete_branch.assert_not_called()

    # 2. Non-upgrade-* branch MUST NEVER be deleted
    user_branch_upg = SimpleNamespace(
        upgrade_branch="dev",
        matrix_json={"branch_policy": {"in_place": False}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, user_branch_upg)
    git_branch_svc.delete_branch.assert_not_called()

    # 3. Ephemeral upgrade-* branch with in_place=False IS stopped and deleted
    ephemeral_upg = SimpleNamespace(
        upgrade_branch="upgrade-1.21.4-abcd",
        matrix_json={"branch_policy": {"in_place": False}},
    )
    await svc._cleanup_ephemeral_upgrade_branch("srv1", tmp_path, ephemeral_upg)
    branch_rt_svc.stop_branch_runtime.assert_awaited_once_with(
        "srv1", Path(os.path.abspath(str(tmp_path))), "upgrade-1.21.4-abcd"
    )
    git_branch_svc.delete_branch.assert_called_once()


@pytest.mark.asyncio
async def test_cv20_apply_advanced_preflight_blocks_dirty_worktree_before_backup(
    tmp_path: Path,
) -> None:
    layout = _make_runtime_layout(tmp_path)
    wt = tmp_path / "wt"
    wt.mkdir()
    upgrade_row = SimpleNamespace(
        id="upg1",
        server_id="srv1",
        status="staging",
        upgrade_branch="upgrade-1.21.4",
        target_mc="1.21.4",
        data_template_id="upg-tpl-1",
        matrix_json={"branch_policy": {"targets_main": True, "in_place": False}},
    )
    repo = MagicMock()
    repo.get = AsyncMock(return_value=upgrade_row)

    git_branch_svc = MagicMock()
    git_branch_svc.get_branch = MagicMock(
        return_value=SimpleNamespace(name="upgrade-1.21.4", sha="a" * 40, worktree_path=wt)
    )
    git_branch_svc.has_uncommitted_changes = MagicMock(return_value=True)

    refresh_svc = MagicMock()
    refresh_svc.refresh = AsyncMock()

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=repo,
        git_branch_service=git_branch_svc,
    )
    with pytest.raises(ConflictError, match="uncommitted changes"):
        await svc.apply_advanced_upgrade_to_live(
            "upg1", server_root=tmp_path, refresh_service=refresh_svc
        )
    refresh_svc.refresh.assert_not_awaited()


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_apply_main_upgrade_fails_fast_on_locked_sandbox_worktree_before_download(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = p55_api
    _use_offline_core_jar(api, monkeypatch)
    svc = get_operation_service(api.event_bus)
    lec_key = "fabric/1.21.1/0.16.5/1.0.1"
    await api.lec_builder.ensure_lec(lec_key)
    baseline = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        files=(),
        base_overrides={},
    )
    GitRepositoryService(api.layout).initialize(ADV_SERVER_ID, api.adv_root, baseline)
    LockfileService(api.layout).write(ADV_SERVER_ID, baseline)

    branch_svc = GitBranchService(api.layout)
    branch_svc.create_branch(ADV_SERVER_ID, api.adv_root, "test")
    branch_svc.lock_worktree(ADV_SERVER_ID, api.adv_root, "test", reason="runtime:rt-test-1")

    plan = await api.client.post(
        f"{_ADVANCED}/upgrades/plan",
        json={
            "target_mc": "1.21.1",
            "target_loader_id": "fabric",
            "target_loader_version": "0.16.5",
            "target_lec_key": lec_key,
        },
        headers=api.headers,
    )
    assert plan.status_code == 201, plan.text
    upg_id = plan.json()["id"]

    prepare_spy = AsyncMock(side_effect=AssertionError("prepare must not run when locked"))
    apply_spy = AsyncMock(side_effect=AssertionError("apply must not run when locked"))
    monkeypatch.setattr(ModpackUpgradeService, "prepare_advanced_upgrade_branch", prepare_spy)
    monkeypatch.setattr(ModpackUpgradeService, "apply_advanced_upgrade_to_live", apply_spy)

    apply_res = await api.client.post(
        f"{_ADVANCED}/upgrades/{upg_id}/apply",
        json={"async_mode": True},
        headers=api.headers,
    )
    assert apply_res.status_code == 409, apply_res.text
    assert "Stop running branch sandbox(es) before updating main: test" in apply_res.text
    prepare_spy.assert_not_awaited()
    apply_spy.assert_not_awaited()
    ops = await svc.list_operations(target_type="server", target_id=ADV_SERVER_ID)
    assert [op for op in ops if op.type == "SERVER_UPGRADE"] == []


@pytest.mark.asyncio
async def test_cv22_plan_upgrade_emits_downgrade_warning(tmp_path: Path) -> None:
    layout = _make_runtime_layout(tmp_path)
    current_lf = LockfileV21(
        format=2,
        mc="1.21.4",
        loader=LoaderRef(id="paper", version="130"),
        base_overrides={},
        files=(),
    )
    created_payload: dict[str, Any] = {}

    async def _fake_create(**kwargs: Any) -> Any:
        created_payload.update(kwargs)
        return SimpleNamespace(id="upg-down", **kwargs)

    repo = MagicMock()
    repo.create = AsyncMock(side_effect=_fake_create)
    repo.list_for_server = AsyncMock(return_value=[])

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=repo,
    )
    await svc.plan_upgrade(
        "srv1",
        target_mc="1.20.4",
        target_loader=LoaderRef(id="paper", version="496"),
        mode="simple",
        current_lockfile=current_lf,
    )
    matrix_json = created_payload["matrix_json"]
    assert "downgrade_world_and_config_warning" in matrix_json
    assert "1.21.4" in matrix_json["downgrade_world_and_config_warning"]
    assert "1.20.4" in matrix_json["downgrade_world_and_config_warning"]


@pytest.mark.asyncio
async def test_plan_upgrade_branch_not_blocked_by_pinned_live_snapshot(tmp_path: Path) -> None:
    layout = _make_runtime_layout(tmp_path)
    current_lf = LockfileV21(
        format=2,
        mc="1.21.4",
        loader=LoaderRef(id="paper", version="130"),
        base_overrides={},
        files=(),
    )

    async def _fake_create(**kwargs: Any) -> Any:
        return SimpleNamespace(id="upg-branch", **kwargs)

    repo = MagicMock()
    repo.create = AsyncMock(side_effect=_fake_create)
    repo.list_for_server = AsyncMock(
        return_value=[SimpleNamespace(status="active_pinned")]
    )

    svc = ModpackUpgradeService(
        layout=layout,
        session_factory=MagicMock(),
        upgrade_repo=repo,  # type: ignore[arg-type]
    )
    svc._is_branch_online_or_locked = AsyncMock(return_value=False)  # type: ignore[method-assign]

    upgrade, _matrix = await svc.plan_upgrade(
        "srv1",
        target_mc="1.21.4",
        target_loader=LoaderRef(id="paper", version="496"),
        mode="advanced",
        branch="feat-work",
        current_lockfile=current_lf,
    )
    from app.modules.versioning.application.modpack_upgrade_service import (
        extract_upgrade_branch_policy,
    )

    policy = extract_upgrade_branch_policy(upgrade.matrix_json)
    assert policy["targets_main"] is False

    with pytest.raises(ConflictError, match="waiting for confirmation"):
        await svc.plan_upgrade(
            "srv1",
            target_mc="1.21.4",
            target_loader=LoaderRef(id="paper", version="496"),
            mode="simple",
            current_lockfile=current_lf,
        )


def test_user_facing_failure_message_hides_unexpected_errors() -> None:
    from app.api.v1.routers.modpacks_upgrades import _user_facing_failure_message

    assert _user_facing_failure_message(ConflictError("plain message")) == "plain message"
    message = _user_facing_failure_message(
        RuntimeError("Lock order violation: internal detail at /secret/path")
    )
    assert "Lock order" not in message
    assert "/secret/path" not in message
    assert message == "The operation failed unexpectedly. Check the server logs for details."


@pytest.mark.asyncio
async def test_cv13_execute_simple_upgrade_honors_run_health_gate_false(
    tmp_path: Path,
) -> None:
    from app.modules.versioning.application.lockfile_service import LockfileService

    layout = _make_runtime_layout(tmp_path)
    srv_root = tmp_path / "srv"
    srv_root.mkdir()
    prev_lf = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="vanilla", version="1.20.4"),
        base_overrides={},
        files=(),
    )
    LockfileService(layout).write("srv1", prev_lf)

    upgrade_row = SimpleNamespace(
        id="upg-hg-off",
        server_id="srv1",
        mode="simple",
        status="planned",
        source_mc="1.20.4",
        target_mc="1.21.4",
        source_loader_id="vanilla",
        source_loader_version="1.20.4",
        target_loader_id="vanilla",
        target_loader_version="1.21.4",
        target_lec_key=None,
        plan_json=None,
        matrix_json={
            "source_mc": "1.20.4",
            "target_mc": "1.21.4",
            "source_loader": {"id": "vanilla", "version": "1.20.4"},
            "target_loader": {"id": "vanilla", "version": "1.21.4"},
            "entries": [],
            "branch_policy": {"source_branch": "main", "in_place": False, "targets_main": True},
        },
        pre_upgrade_backup_id=None,
        class_c_snapshot_id=None,
    )
    status_updates: list[tuple[str, dict[str, Any]]] = []

    async def _fake_update(_upg_id: str, status: str, **kw: Any) -> Any:
        status_updates.append((status, kw))
        return upgrade_row

    repo = MagicMock()
    repo.get = AsyncMock(return_value=upgrade_row)
    repo.update_status = AsyncMock(side_effect=_fake_update)
    repo.list_for_server = AsyncMock(return_value=[])

    captured_req: list[LiveRefreshRequest] = []

    async def _fake_refresh(req: LiveRefreshRequest, **_kw: Any) -> Any:
        captured_req.append(req)
        return SimpleNamespace(
            rolled_back=False,
            journal=SimpleNamespace(journal_id="j1", target_main_sha=None),
            pre_upgrade_backup_id="bk1",
            class_c_snapshot_id="c1",
        )

    refresh_svc = MagicMock()
    refresh_svc.refresh = AsyncMock(side_effect=_fake_refresh)
    refresh_svc._repository.list_retained_previous_trees = AsyncMock(return_value=[])
    refresh_svc._repository.get_active_for_server = AsyncMock(return_value=None)

    svc = ModpackUpgradeService(layout=layout, session_factory=MagicMock(), upgrade_repo=repo)
    svc._ensure_cas_and_lec = AsyncMock(return_value=([], None))  # type: ignore[method-assign]

    await svc.execute_simple_upgrade(
        "upg-hg-off",
        server_root=srv_root,
        refresh_service=refresh_svc,
        health_gate=None,
        run_health_gate=False,
    )
    assert len(captured_req) == 1
    assert captured_req[0].run_health_gate is False
    assert status_updates[-1][0] == "confirmed"
    assert status_updates[-1][1]["health_gate_passed"] is False
    assert status_updates[-1][1]["matrix_json"]["health_gate_skipped"] is True


# --- Atomic panel integration key creation ---


class TestPanelIntegrationKeyAtomicCreation:
    def test_concurrent_creation_yields_one_complete_0600_key(self, tmp_path: Path) -> None:
        from concurrent.futures import ThreadPoolExecutor

        from app.modules.versioning.infrastructure import panel_secret_store as store

        path = tmp_path / ".onx-integration.key"

        def _load() -> bytes:
            return store._load_or_create_local_key(path)

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _i: _load(), range(16)))

        assert len(set(results)) == 1
        key = results[0]
        assert len(key) == 32
        assert path.read_bytes() == key.hex().encode("ascii")
        if os.name == "posix":
            assert (path.stat().st_mode & 0o777) == 0o600
        assert list(tmp_path.glob(".onx-integration.key.*")) == []
        # A later load returns the identical key.
        assert store._load_or_create_local_key(path) == key

    def test_fsync_failure_leaves_no_temp_or_final_key(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.versioning.infrastructure import panel_secret_store as store

        path = tmp_path / ".onx-integration.key"

        def _boom(_fd: int) -> None:
            raise OSError(5, "fsync failed")

        monkeypatch.setattr(store.os, "fsync", _boom)
        with pytest.raises(SecurityPermissionError):
            store._load_or_create_local_key(path)
        assert not path.exists()
        assert list(tmp_path.glob(".onx-integration.key*")) == []


# --- Fabric/Quilt JAR inspection compression gate ---


def _jar_bytes(entries: dict[str, bytes], compression: int) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=compression) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


class TestFabricQuiltJarCompressionGate:
    @pytest.mark.parametrize(
        "compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
    )
    def test_fabric_jar_with_unsafe_compression_yields_no_ids(self, compression: int) -> None:
        jar = _jar_bytes(
            {"fabric.mod.json": b'{"id": "evilmod", "depends": {"fabricloader": "*"}}'},
            compression,
        )
        provided, required = router._inspect_fabric_quilt_jar_deps(jar)
        assert provided == set()
        assert required == set()

    def test_fabric_jar_deflated_yields_ids(self) -> None:
        jar = _jar_bytes(
            {"fabric.mod.json": b'{"id": "goodmod", "depends": {"fabricloader": "*"}}'},
            zipfile.ZIP_DEFLATED,
        )
        provided, required = router._inspect_fabric_quilt_jar_deps(jar)
        assert provided == {"goodmod"}
        assert required == {"fabricloader"}

    def test_quilt_jar_with_unsafe_compression_yields_no_ids(self) -> None:
        quilt = json.dumps(
            {"quilt_loader": {"id": "quiltmod", "depends": [{"id": "quilted-fabric-api"}]}}
        ).encode()
        jar = _jar_bytes({"quilt.mod.json": quilt}, zipfile.ZIP_LZMA)
        provided, required = router._inspect_fabric_quilt_jar_deps(jar)
        assert provided == set()
        assert required == set()

    def test_nested_jar_with_unsafe_inner_compression_is_ignored(self) -> None:
        inner = _jar_bytes(
            {"fabric.mod.json": b'{"id": "innermod"}'}, zipfile.ZIP_BZIP2
        )
        outer = _jar_bytes(
            {
                "fabric.mod.json": (
                    b'{"id": "outermod", "jars": [{"file": "META-INF/jars/inner.jar"}]}'
                ),
                "META-INF/jars/inner.jar": inner,
            },
            zipfile.ZIP_DEFLATED,
        )
        provided, _required = router._inspect_fabric_quilt_jar_deps(outer)
        assert provided == {"outermod"}
        assert "innermod" not in provided

    def test_nested_jar_deflated_inner_yields_ids(self) -> None:
        inner = _jar_bytes(
            {"fabric.mod.json": b'{"id": "innermod"}'}, zipfile.ZIP_DEFLATED
        )
        outer = _jar_bytes(
            {
                "fabric.mod.json": (
                    b'{"id": "outermod", "jars": [{"file": "META-INF/jars/inner.jar"}]}'
                ),
                "META-INF/jars/inner.jar": inner,
            },
            zipfile.ZIP_DEFLATED,
        )
        provided, _required = router._inspect_fabric_quilt_jar_deps(outer)
        assert provided == {"outermod", "innermod"}

    @pytest.mark.parametrize(
        "compression", [zipfile.ZIP_LZMA, zipfile.ZIP_BZIP2], ids=["lzma", "bzip2"]
    )
    def test_validate_archive_quarantine_rejects_unsafe_compression(
        self, compression: int
    ) -> None:
        from app.core.exceptions import ModpackFormatError
        from app.modules.versioning.infrastructure.modpack_parser import (
            validate_archive_quarantine,
        )

        raw = _jar_bytes({"modrinth.index.json": b'{"formatVersion": 1}'}, compression)
        with (
            zipfile.ZipFile(io.BytesIO(raw), "r") as zf,
            pytest.raises(ModpackFormatError, match="Unsupported ZIP compression"),
        ):
            validate_archive_quarantine(zf)
