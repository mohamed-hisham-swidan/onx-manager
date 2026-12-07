"""Modpack install, 1-click upgrade orchestration, and Simple 5-step staging (P5.5).

Covers:
- ``SQLServerUpgradeRepository``: async CRUD over ``server_upgrades``.
- ``SimpleStagingExporter``: Git-free 5-step clean staging into ``<server_root>.staging/``.
- ``ModpackUpgradeService``:
  - ``plan_upgrade`` (Simple baseline adoption + hash-only compatibility matrix)
  - ``resolve_manual_upload`` (CurseForge manual upload verification + matrix re-eval)
  - ``prepare_advanced_upgrade_branch`` (blocker gate, CAS/LEC, ``upgrade/<target>``, 3-way merge)
  - ``start_advanced_upgrade_test`` (disposable ``DataTemplateService`` clone + branch runtime)
  - ``apply_advanced_upgrade_to_live`` (discard test template, quiesce+backup BEFORE merge, gate)
  - ``execute_simple_upgrade`` (blocker gate, baseline lockfile, 3-way merge, Simple 5-step swap)
  - ``confirm_upgrade_and_unpin`` (unpins backup + Class-C snapshot, confirms journal)
  - ``emergency_rollback_upgrade`` (triad rollback + lockfile restore)
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import shutil
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, cast

from sqlalchemy import delete, select

from app.core.allowlist import (
    SymlinkEscapeError,
    classify,
    open_safe_path_fd,
    validate_canonical_relpath,
)
from app.core.exceptions import (
    BranchRuntimeActiveError,
    ConflictError,
    DownloadError,
    DownloadTimeoutError,
    LecMissingError,
    MergeConflictError,
    NotFoundError,
    ServerModeVersioningDisabledError,
    ValidationError,
)
from app.core.host_state import HostStateLayout, validate_server_segment
from app.modules.backup.infrastructure.models import BackupJobModel
from app.modules.plugin.infrastructure.providers.modrinth import ModrinthProvider
from app.modules.server.application.services.jar_service import (
    DEFAULT_FABRIC_INSTALLER_VERSION,
    FABRIC_META_BASE_URLS,
    get_fabric_meta_bases,
    is_invalid_fabric_installer_version,
    resolve_fabric_installer_version,
    resolve_forge_build,
    resolve_neoforge_build,
    resolve_paper_build,
    resolve_quilt_loader_version,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.application.baseline_adoption import (
    ensure_simple_baseline_lockfile,
)
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.refresh_orchestrator import (
    RETENTION_UNTIL_CONFIRM,
    LiveRefreshRequest,
    LiveRefreshResult,
    LiveRefreshService,
    RollbackResult,
    _finish_before_cancelling,
    run_thread_shielded,
)
from app.modules.versioning.application.upgrade_health_gate import (
    UpgradeHealthGateEvaluator,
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
    ModpackRef,
    Origin,
    dump_lockfile,
    parse_lec_key,
    parse_lockfile,
)
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    BranchStartRequest,
    BranchStartResult,
)
from app.modules.versioning.infrastructure.clean_export import (
    _FORBIDDEN_EXPORT_NAMES,
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.curseforge_adapter import (
    resolve_manual_download_upload,
)
from app.modules.versioning.infrastructure.data_templates import DataTemplateService
from app.modules.versioning.infrastructure.download_allowlist import (
    VerifiedDownloadResult,
    download_verified_to_cas,
)
from app.modules.versioning.infrastructure.fs_atomic import atomic_write_private
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_merge import GitMergeService
from app.modules.versioning.infrastructure.git_repository import validate_server_root
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.lec_builder import LecBuilder
from app.modules.versioning.infrastructure.lec_store import LecEntryMetadata, LecStore
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerDataTemplateModel,
    ServerRuntimeModel,
    ServerUpgradeModel,
)
from app.modules.versioning.infrastructure.modpack_parser import (
    MAX_CLASS_B_FILE_BYTES,
    InstallPlan,
    InstallPlanFile,
    InstallPlanOverride,
    ManualDownloadBlocker,
)
from app.modules.versioning.infrastructure.refresh_journal import RefreshJournalRecord
from app.modules.versioning.infrastructure.upgrade_matrix import (
    CompatibilityMatrix,
    MatrixStatus,
    build_compatibility_matrix,
)

_TERMINAL_UPGRADE_STATUSES = frozenset({"confirmed", "rolled_back", "failed", "cancelled"})
PRE_APPLY_DRAFT_STATUSES = frozenset(
    {"planned", "blocked", "awaiting_manual_uploads", "needs_resolution"}
)
DISCARDABLE_PRE_APPLY_STATUSES = PRE_APPLY_DRAFT_STATUSES | frozenset({"staging", "testing"})
_SKIP_TREE_DIRS = frozenset({".git", ".onx", ".onx-manager", ".mcsmanager"})


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _sanitize_upgrade_slug(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(raw).strip()).strip("-.")
    return (cleaned or "target")[:64]


def extract_upgrade_branch_policy(
    matrix_json: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Read the persisted branch-upgrade target policy from ``matrix_json``."""
    raw = matrix_json.get("branch_policy") if isinstance(matrix_json, Mapping) else None
    if isinstance(raw, Mapping):
        source_branch = str(raw.get("source_branch") or "main").strip() or "main"
        target_raw = raw.get("target_branch")
        target_branch = str(target_raw).strip() if target_raw else None
        in_place = bool(raw.get("in_place", False))
        targets_main = bool(raw.get("targets_main", source_branch == "main"))
        return {
            "source_branch": source_branch,
            "target_branch": target_branch,
            "in_place": in_place,
            "targets_main": targets_main,
        }
    return {
        "source_branch": "main",
        "target_branch": None,
        "in_place": False,
        "targets_main": True,
    }


def _install_plan_file_from_dict(item: Mapping[str, Any]) -> InstallPlanFile:
    return InstallPlanFile(
        path=str(item["path"]),
        sha1=str(item["sha1"]),
        size=int(item["size"]),
        downloads=tuple(str(u) for u in (item.get("downloads") or ())),
        sha512=item.get("sha512"),
        sha256=item.get("sha256"),
        env_server=str(item.get("env_server") or EnvServer.REQUIRED.value),
        optional=bool(item.get("optional", False)),
        origin=Origin(str(item.get("origin") or Origin.MODRINTH.value)),
        project_id=item.get("project_id"),
        version_id=item.get("version_id"),
        source_layer=str(item.get("source_layer") or "index"),
        curseforge_project_id=item.get("curseforge_project_id"),
        curseforge_file_id=item.get("curseforge_file_id"),
    )


def _install_plan_from_dict(data: Mapping[str, Any]) -> InstallPlan:
    files = tuple(
        _install_plan_file_from_dict(item)
        for item in (data.get("files") or ())
    )
    skipped_client_entries = tuple(
        _install_plan_file_from_dict(item)
        for item in (data.get("skipped_client_entries") or ())
    )
    overrides = tuple(
        InstallPlanOverride(
            path=str(item["path"]),
            archive_path=str(item["archive_path"]),
            source_layer=str(item["source_layer"]),
            classification=str(item["classification"]),
            sha256=str(item["sha256"]),
            sha512=str(item["sha512"]),
            sha1=str(item["sha1"]),
            size=int(item["size"]),
        )
        for item in (data.get("overrides") or ())
    )
    blockers = tuple(
        ManualDownloadBlocker(
            path=str(item["path"]),
            filename=str(item["filename"]),
            project_id=item.get("project_id"),
            file_id=item.get("file_id"),
            webpage_url=str(item.get("webpage_url") or ""),
            expected_size=item.get("expected_size"),
            expected_sha1=item.get("expected_sha1"),
            expected_sha512=item.get("expected_sha512"),
            required=bool(item.get("required", True)),
            reason=str(item.get("reason") or "download_url_null"),
            blocker_type=str(item.get("blocker_type") or "manual_download_required"),
            resolved=bool(item.get("resolved", False)),
            resolved_sha256=item.get("resolved_sha256"),
        )
        for item in (data.get("manual_blockers") or ())
    )
    return InstallPlan(
        source=str(data["source"]),
        project_id=str(data["project_id"]),
        version_id=str(data["version_id"]),
        version_label=str(data["version_label"]),
        index_sha256=str(data["index_sha256"]),
        mc_version=str(data["mc_version"]),
        loader_id=str(data["loader_id"]),
        loader_version=str(data["loader_version"]),
        files=files,
        overrides=overrides,
        manual_blockers=blockers,
        skipped_client_files=tuple(str(p) for p in (data.get("skipped_client_files") or ())),
        skipped_client_entries=skipped_client_entries,
        skipped_optional_files=tuple(str(p) for p in (data.get("skipped_optional_files") or ())),
        skipped_client_override_jars=tuple(
            str(p) for p in (data.get("skipped_client_override_jars") or ())
        ),
        discarded_paths=tuple(str(p) for p in (data.get("discarded_paths") or ())),
        warnings=tuple(str(w) for w in (data.get("warnings") or ())),
    )


def _write_safe_file(root: Path, relpath: str, data: bytes) -> None:
    norm = validate_canonical_relpath(relpath)
    fd = open_safe_path_fd(
        str(root),
        norm,
        flags=os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
        mode=0o644,
        allow_create_parents=True,
    )
    try:
        offset = 0
        view = memoryview(data)
        while offset < len(data):
            written = os.write(fd, view[offset:])
            if written <= 0:
                raise OSError("short write")
            offset += written
    finally:
        os.close(fd)


def _collect_class_b_from_dir(root: Path) -> dict[str, bytes]:
    collected: dict[str, bytes] = {}
    if not root.is_dir() or root.is_symlink():
        return collected
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_TREE_DIRS)
        for filename in sorted(filenames):
            full = Path(dirpath) / filename
            if full.is_symlink():
                continue
            relpath = full.relative_to(root).as_posix()
            if classify(relpath) != "B":
                continue
            try:
                fd = open_safe_path_fd(str(root), relpath, flags=os.O_RDONLY)
            except (OSError, SymlinkEscapeError):
                continue
            try:
                st = os.fstat(fd)
                if st.st_size > MAX_CLASS_B_FILE_BYTES:
                    continue
                data = os.read(fd, MAX_CLASS_B_FILE_BYTES + 1)
            finally:
                os.close(fd)
            if len(data) <= MAX_CLASS_B_FILE_BYTES:
                collected[relpath] = data
    return collected


class SQLServerUpgradeRepository:
    """Async SQLAlchemy repository for ``server_upgrades`` rows."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory

    async def create(
        self,
        *,
        server_id: str,
        target_mc: str,
        target_loader_id: str,
        target_loader_version: str,
        mode: str = "simple",
        kind: str = "server_upgrade",
        status: str = "planned",
        source_mc: str | None = None,
        source_loader_id: str | None = None,
        source_loader_version: str | None = None,
        target_lec_key: str | None = None,
        upgrade_branch: str | None = None,
        operation_id: str | None = None,
        plan_json: dict[str, Any] | None = None,
        matrix_json: dict[str, Any] | None = None,
        manual_blockers_json: list[dict[str, Any]] | None = None,
        upgrade_id: str | None = None,
    ) -> ServerUpgradeModel:
        now = _utcnow()
        row = ServerUpgradeModel(
            id=upgrade_id or str(uuid.uuid4()),
            server_id=server_id,
            kind=kind,
            mode=mode,
            status=status,
            source_mc=source_mc,
            target_mc=target_mc,
            source_loader_id=source_loader_id,
            source_loader_version=source_loader_version,
            target_loader_id=target_loader_id,
            target_loader_version=target_loader_version,
            target_lec_key=target_lec_key,
            upgrade_branch=upgrade_branch,
            operation_id=operation_id,
            plan_json=plan_json,
            matrix_json=matrix_json,
            manual_blockers_json=manual_blockers_json,
            pinned_until_confirm=False,
            health_gate_passed=False,
            created_at=now,
            updated_at=now,
        )
        async with self._session_factory() as session:
            session.add(row)
            await session.commit()
            await session.refresh(row)
            return row

    async def get(self, upgrade_id: str) -> ServerUpgradeModel | None:
        async with self._session_factory() as session:
            return await session.get(ServerUpgradeModel, upgrade_id)

    async def get_active_for_server(self, server_id: str) -> ServerUpgradeModel | None:
        async with self._session_factory() as session:
            res = await session.execute(
                select(ServerUpgradeModel)
                .where(
                    ServerUpgradeModel.server_id == server_id,
                    ~ServerUpgradeModel.status.in_(tuple(_TERMINAL_UPGRADE_STATUSES)),
                )
                .order_by(ServerUpgradeModel.created_at.desc())
            )
            return res.scalars().first()

    async def list_for_server(self, server_id: str) -> list[ServerUpgradeModel]:
        async with self._session_factory() as session:
            res = await session.execute(
                select(ServerUpgradeModel)
                .where(ServerUpgradeModel.server_id == server_id)
                .order_by(ServerUpgradeModel.created_at.desc())
            )
            return list(res.scalars().all())

    async def update_status(
        self,
        upgrade_id: str,
        status: str,
        **fields: Any,
    ) -> ServerUpgradeModel:
        async with self._session_factory() as session:
            row = await session.get(ServerUpgradeModel, upgrade_id)
            if row is None:
                raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")
            writable = cast(Any, row)
            writable.status = status
            writable.updated_at = _utcnow()
            for key, value in fields.items():
                if not hasattr(row, key):
                    raise ValidationError(
                        f"Unknown ServerUpgradeModel field '{key}'", field="field"
                    )
                setattr(writable, key, value)
            await session.commit()
            await session.refresh(row)
            return row


class SimpleStagingExporter:
    """Git-free 5-step Simple Mode clean staging into ``<server_root>.staging/``."""

    def __init__(
        self,
        layout: HostStateLayout,
        *,
        target_lockfile: LockfileV21,
        merged_class_b: Mapping[str, bytes] | None = None,
        deleted_class_b: Iterable[str] = (),
        cas: ArtifactCas | None = None,
        lec_store: LecStore | None = None,
        verified_lec: LecEntryMetadata | None = None,
        panel_properties: Mapping[str, str] | None = None,
        jvm_args: str = "",
        secrets: Mapping[str, str] | None = None,
    ) -> None:
        self._layout = layout
        self._target_lockfile = target_lockfile
        self._merged_class_b = dict(merged_class_b or {})
        self._deleted_class_b = frozenset(deleted_class_b)
        self._cas = cas or ArtifactCas(layout.cas)
        self._lec_store = lec_store or LecStore(layout)
        self._verified_lec = verified_lec
        self._panel_properties = dict(panel_properties or {})
        self._jvm_args = jvm_args
        self._secrets = dict(secrets or {})
        self._clean_export = CleanExportService(layout, cas=self._cas)

    def __call__(
        self,
        staging: Path,
        commit_sha: str,
        *,
        export_id: str,
        fencing_verifier: Callable[[], None],
    ) -> None:
        del commit_sha  # Simple mode is Git-free.
        if os.name != "posix":
            raise ServerModeVersioningDisabledError(
                "Staging swap requires a POSIX host"
            )
        destination = self._clean_export._prepare_destination(staging)
        try:
            # Step 2: write merged Class-B files
            for relpath, content in sorted(self._merged_class_b.items()):
                norm = validate_canonical_relpath(relpath)
                if norm in self._deleted_class_b:
                    continue
                if norm.lower() in _FORBIDDEN_EXPORT_NAMES:
                    raise ValidationError(
                        f"Forbidden executable rejected in staging: '{norm}'",
                        field="path",
                    )
                if classify(norm) != "B":
                    raise ValidationError(
                        f"Simple staging Class-B map received non-Class-B path: '{norm}'",
                        field="path",
                    )
                _write_safe_file(destination, norm, content)

            # Informational lockfile copy inside container staging tree
            _write_safe_file(
                destination,
                ".onx-manager/onx-jars.lock.json",
                dump_lockfile(self._target_lockfile),
            )

            # Step 3: materialize Class-A binaries from CAS (st_nlink == 1)
            self._clean_export._materialize_class_a(destination, self._target_lockfile)

            # Step 4: attach target LEC (st_nlink == 1)
            if self._target_lockfile.lec is not None:
                self._lec_store.attach_to_target(
                    self._target_lockfile.lec.key, destination, verified=self._verified_lec
                )

            # Step 5: inject Class D LAST (eula.txt, user_jvm_args.txt, panel properties, secrets)
            dummy_req = CleanExportRequest(
                server_id="simple-staging",
                server_root=destination.parent,
                commit_sha="0" * 40,
                destination=destination,
                lockfile=self._target_lockfile,
                export_id=export_id,
                panel_properties=self._panel_properties,
                jvm_args=self._jvm_args,
                secrets=self._secrets,
            )
            self._clean_export._inject_class_d(destination, dummy_req)
            file_count, total_bytes = self._clean_export._measure_export(destination)
            fencing_verifier()
            self._clean_export._write_marker(
                destination, file_count, total_bytes, export_id
            )
        except BaseException:
            shutil.rmtree(destination, ignore_errors=True)
            raise


def _default_target_lec_key(
    target_mc: str,
    target_loader: LoaderRef,
    *,
    fabric_installer_version: str = DEFAULT_FABRIC_INSTALLER_VERSION,
) -> str | None:
    loader_id = (target_loader.id or "").strip().lower()
    loader_ver = (target_loader.version or "latest").strip() or "latest"
    mc_ver = (target_mc or "").strip()
    if not mc_ver or not loader_id:
        return None
    if loader_id == "fabric":
        effective_installer = (fabric_installer_version or "").strip()
        if is_invalid_fabric_installer_version(effective_installer, loader_ver):
            effective_installer = DEFAULT_FABRIC_INSTALLER_VERSION
        return f"fabric/{mc_ver}/{loader_ver}/{effective_installer}"
    if loader_id in ("purpur", "paper", "forge", "neoforge", "quilt"):
        return f"{loader_id}/{mc_ver}/{loader_ver}"
    return None


async def _resolve_purpur_latest_build(mc_version: str) -> str | None:
    """Resolve the latest concrete Purpur build number for ``mc_version``."""
    mc_clean = (mc_version or "").strip()
    if not mc_clean:
        return None
    import aiohttp

    url = f"https://api.purpurmc.org/v2/purpur/{mc_clean}"
    timeout = aiohttp.ClientTimeout(total=10, connect=3, sock_connect=3, sock_read=8)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as resp:
            if resp.status != 200:
                return None
            payload = await resp.json()
            builds = payload.get("builds") if isinstance(payload, dict) else None
            latest = builds.get("latest") if isinstance(builds, dict) else None
            if latest is not None and str(latest).strip():
                return str(latest).strip()
    except Exception:
        return None
    return None


async def _resolve_fabric_latest_loader_version(mc_version: str) -> str | None:
    """Resolve the latest stable Fabric loader version for ``mc_version``."""
    mc_clean = (mc_version or "").strip()
    if not mc_clean:
        return None
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=10, connect=3, sock_connect=3, sock_read=8)
    for base_url in get_fabric_meta_bases(include_community_mirror=False):
        url = f"{base_url}/v2/versions/loader/{mc_clean}"
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session, session.get(url) as resp:
                if resp.status != 200:
                    continue
                loaders = await resp.json()
                if not isinstance(loaders, list) or not loaders:
                    continue
                chosen = next(
                    (
                        item
                        for item in loaders
                        if isinstance(item, dict)
                        and isinstance(item.get("loader"), dict)
                        and item["loader"].get("stable")
                        and item["loader"].get("version")
                    ),
                    loaders[0],
                )
                if isinstance(chosen, dict) and isinstance(chosen.get("loader"), dict):
                    ver = str(chosen["loader"].get("version") or "").strip()
                    if ver:
                        return ver
        except Exception:
            continue
    return None


async def _resolve_latest_loader_version(loader_id: str, mc_version: str) -> str | None:
    """Resolve ``"latest"`` or empty loader version to a concrete build/version string."""
    loader = (loader_id or "").strip().lower()
    mc_clean = (mc_version or "").strip()
    if not loader or not mc_clean:
        return None
    if loader == "paper":
        resolution = await resolve_paper_build(mc_clean)
        build_id = getattr(resolution, "build_id", None)
        return str(build_id).strip() if build_id is not None else None
    if loader == "purpur":
        return await _resolve_purpur_latest_build(mc_clean)
    if loader == "forge":
        full_ver = await resolve_forge_build(mc_clean)
        if not full_ver:
            return None
        prefix = f"{mc_clean}-"
        return full_ver[len(prefix) :] if full_ver.startswith(prefix) else full_ver
    if loader == "neoforge":
        return await resolve_neoforge_build(mc_clean)
    if loader == "quilt":
        return await resolve_quilt_loader_version(mc_clean)
    if loader == "fabric":
        return await _resolve_fabric_latest_loader_version(mc_clean)
    return None


async def _normalize_target_lec_key(
    target_lec_key: str | None,
    *,
    target_mc: str | None = None,
    target_loader: LoaderRef | None = None,
) -> str | None:
    if target_lec_key:
        raw_parts = target_lec_key.strip("/").split("/")
        if len(raw_parts) >= 3:
            loader = raw_parts[0].strip().lower()
            mc_seg = raw_parts[1].strip()
            ver_seg = raw_parts[2].strip()
            if loader in ("paper", "purpur", "forge", "neoforge", "quilt", "fabric") and (
                not ver_seg or ver_seg.lower() == "latest"
            ):
                resolved_ver = await _resolve_latest_loader_version(loader, mc_seg)
                if resolved_ver:
                    if loader == "fabric":
                        raw_installer = raw_parts[3].strip() if len(raw_parts) >= 4 else ""
                        if not raw_installer or is_invalid_fabric_installer_version(
                            raw_installer, resolved_ver
                        ):
                            raw_installer = await resolve_fabric_installer_version()
                            if is_invalid_fabric_installer_version(raw_installer, resolved_ver):
                                raw_installer = DEFAULT_FABRIC_INSTALLER_VERSION
                        return f"fabric/{mc_seg}/{resolved_ver}/{raw_installer}"
                    return f"{loader}/{mc_seg}/{resolved_ver}"
        if target_lec_key.startswith("fabric/"):
            with contextlib.suppress(Exception):
                parts = parse_lec_key(target_lec_key)
                if parts.loader == "fabric" and is_invalid_fabric_installer_version(
                    parts.installer, parts.version
                ):
                    installer_ver = await resolve_fabric_installer_version()
                    if is_invalid_fabric_installer_version(installer_ver, parts.version):
                        installer_ver = DEFAULT_FABRIC_INSTALLER_VERSION
                    return f"fabric/{parts.mc}/{parts.version}/{installer_ver}"
        return target_lec_key

    if target_mc is None or target_loader is None:
        return None

    loader_id = (target_loader.id or "").strip().lower()
    loader_ver = (target_loader.version or "").strip()
    effective_loader = target_loader
    if loader_id in ("paper", "purpur", "forge", "neoforge", "quilt", "fabric") and (
        not loader_ver or loader_ver.lower() == "latest"
    ):
        resolved_ver = await _resolve_latest_loader_version(loader_id, target_mc)
        if resolved_ver:
            effective_loader = LoaderRef(id=loader_id, version=resolved_ver)

    if loader_id == "fabric":
        installer_ver = await resolve_fabric_installer_version()
        return _default_target_lec_key(
            target_mc,
            effective_loader,
            fabric_installer_version=installer_ver,
        )
    return _default_target_lec_key(target_mc, effective_loader)


def _is_root_jar_path(relpath: str) -> bool:
    norm = relpath.replace("\\", "/").lstrip("./")
    return "/" not in norm and norm.lower().endswith(".jar")


def _build_rollback_diagnostic(upgrade: Any, res: LiveRefreshResult) -> tuple[str, str]:
    step_label = str(getattr(res.health, "failed_step", None) or "HEALTH_GATE_FAILED")
    raw_reason = str(getattr(res.health, "reason", None) or "Health gate failed")
    src_loader = getattr(upgrade, "source_loader_id", None)
    src_mc = getattr(upgrade, "source_mc", None)
    src_label = " ".join(str(p) for p in (src_loader, src_mc) if p).strip()
    suffix = (
        f" Automatically rolled back to {src_label}."
        if src_label
        else " Automatically rolled back."
    )
    diag = f"Health Gate ({step_label}) failed: {raw_reason}.{suffix}"
    return step_label[:64], diag[:512]


def parse_mc_semver_tuple(raw: str | None) -> tuple[int, int, int] | None:
    """Parse a Minecraft release string (e.g. ``'1.21.4'``) into ``(major, minor, patch)``."""
    text = str(raw or "").strip()
    if not text:
        return None
    m = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", text)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def is_forward_mc_upgrade(source_mc: str | None, target_mc: str | None) -> bool:
    """Return True strictly when both MC versions parse and ``target_mc > source_mc``."""
    src = parse_mc_semver_tuple(source_mc)
    tgt = parse_mc_semver_tuple(target_mc)
    if src is None or tgt is None:
        return False
    return tgt > src


class ModpackUpgradeService:
    """Orchestrates P5.5 upgrade planning, branch testing, Simple/Advanced swaps, and pins."""

    def __init__(
        self,
        layout: HostStateLayout,
        session_factory: Callable[[], Any],
        *,
        upgrade_repo: SQLServerUpgradeRepository | None = None,
        cas: ArtifactCas | None = None,
        lockfile_service: LockfileService | None = None,
        modrinth_client: ModrinthProvider | None = None,
        lec_store: LecStore | None = None,
        lec_builder: LecBuilder | None = None,
        git_branch_service: GitBranchService | None = None,
        git_save_service: GitSaveCommitService | None = None,
        git_merge_service: GitMergeService | None = None,
        data_template_service: DataTemplateService | None = None,
        branch_runtime_service: BranchRuntimeService | None = None,
        clean_export_service: CleanExportService | None = None,
        download_to_cas: Callable[
            ..., Awaitable[VerifiedDownloadResult]
        ] = download_verified_to_cas,
    ) -> None:
        self._layout = layout
        self._session_factory = session_factory
        self._upgrade_repo = upgrade_repo or SQLServerUpgradeRepository(session_factory)
        self._cas = cas or ArtifactCas(layout.cas)
        self._lockfile_service = lockfile_service or LockfileService(layout)
        self._modrinth_client = modrinth_client or ModrinthProvider()
        self._lec_store = lec_store or LecStore(layout)
        self._lec_builder = lec_builder
        self._git_branch_service = git_branch_service or GitBranchService(layout)
        self._git_save_service = git_save_service or GitSaveCommitService(layout)
        self._git_merge_service = git_merge_service or GitMergeService(layout)
        self._data_template_service = data_template_service or DataTemplateService(
            layout, db_session=None
        )
        self._branch_runtime_service = branch_runtime_service
        self._clean_export_service = clean_export_service or CleanExportService(
            layout, branch_service=self._git_branch_service, cas=self._cas
        )
        self._download_to_cas = download_to_cas

    def _cas_file_details(
        self, digest: str, sha512: str | None, sha1: str | None, size: int | None
    ) -> tuple[str, str, int]:
        if sha512 is not None and sha1 is not None and size is not None:
            return sha512, sha1, size
        with self._cas.open_blob(digest) as fh:
            if size is None:
                size = os.fstat(fh.fileno()).st_size
            h512 = hashlib.sha512() if sha512 is None else None
            h1 = hashlib.sha1() if sha1 is None else None
            if h512 is not None or h1 is not None:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    if h512 is not None:
                        h512.update(chunk)
                    if h1 is not None:
                        h1.update(chunk)
        return (
            h512.hexdigest() if h512 is not None else cast(str, sha512),
            h1.hexdigest() if h1 is not None else cast(str, sha1),
            size,
        )

    async def _require_upgrade(self, upgrade_id: str) -> Any:
        upgrade = await self._upgrade_repo.get(upgrade_id)
        if upgrade is None:
            raise NotFoundError(f"Server upgrade '{upgrade_id}' not found")
        return cast(Any, upgrade)

    async def _unpin_pre_upgrade_backup(self, backup_id: str | None) -> None:
        """Release a rollback safety pin so the backup does not stay locked forever."""

        if not backup_id:
            return
        async with self._session_factory() as session:
            row = await session.get(BackupJobModel, str(backup_id))
            if row is not None and bool(row.pinned):
                row.pinned = False
                await session.commit()

    def _pre_upgrade_lockfile_backup_path(self, server_id: str, upgrade_id: str) -> Path:
        return (
            self._layout.server_meta_dir(server_id)
            / f"onx-jars.pre-upgrade.{upgrade_id}.lock.json"
        )

    async def _resolve_server_mode(self, server_id: str, mode: str | None) -> str:
        if mode is not None:
            return mode.lower()
        async with self._session_factory() as session:
            row = await session.get(ServerModel, server_id)
            if row is not None and getattr(row, "mode", None):
                return str(row.mode).lower()
        return "simple"

    def _read_main_lockfile(
        self,
        server_id: str,
        server_root: str | Path | None,
    ) -> LockfileV21:
        if server_root is not None:
            branch = self._git_branch_service.get_branch(server_id, server_root, "main")
            if branch is not None and branch.worktree_path is not None:
                lock_path = branch.worktree_path / "onx-jars.lock.json"
                if lock_path.is_file() and not lock_path.is_symlink():
                    return parse_lockfile(lock_path.read_bytes())
            runner = self._git_branch_service.open_runner(
                server_id, validate_server_root(server_root)
            )
            res = runner.run("show", "main:onx-jars.lock.json", check=False)
            if res.returncode == 0 and res.stdout:
                return parse_lockfile(res.stdout.encode("utf-8"))
        host_lf = self._lockfile_service.read(server_id)
        if host_lf is not None:
            return host_lf
        raise NotFoundError(f"Lockfile not found on main for server '{server_id}'")

    def _read_branch_lockfile(
        self,
        server_id: str,
        server_root: str | Path | None,
        branch_name: str = "main",
    ) -> LockfileV21:
        target = (branch_name or "main").strip() or "main"
        if target == "main":
            return self._read_main_lockfile(server_id, server_root)
        if server_root is None:
            raise NotFoundError(
                f"Lockfile not found on branch '{target}' for server '{server_id}'"
            )
        branch = self._git_branch_service.get_branch(server_id, server_root, target)
        if branch is None:
            raise NotFoundError(f"Branch '{target}' not found for server '{server_id}'")
        if branch.worktree_path is not None:
            lock_path = branch.worktree_path / "onx-jars.lock.json"
            if lock_path.is_file() and not lock_path.is_symlink():
                return parse_lockfile(lock_path.read_bytes())
        runner = self._git_branch_service.open_runner(
            server_id, validate_server_root(server_root)
        )
        res = runner.run("show", f"refs/heads/{target}:onx-jars.lock.json", check=False)
        if res.returncode == 0 and res.stdout:
            return parse_lockfile(res.stdout.encode("utf-8"))
        raise NotFoundError(
            f"Lockfile not found on branch '{target}' for server '{server_id}'"
        )

    async def _is_branch_online_or_locked(
        self,
        server_id: str,
        server_root: str | Path | None,
        branch_name: str,
    ) -> bool:
        if self._branch_runtime_service is not None and server_root is not None:
            reconcile_fn = getattr(
                self._branch_runtime_service, "_reconcile_stale_active_runtimes", None
            )
            if callable(reconcile_fn):
                with contextlib.suppress(Exception):
                    await reconcile_fn(server_id, server_root)
        if server_root is not None:
            git_info = await asyncio.to_thread(
                self._git_branch_service.get_branch, server_id, server_root, branch_name
            )
            if git_info is not None and getattr(git_info, "worktree_locked", False):
                return True
        if self._session_factory is not None:
            async with self._session_factory() as session:
                br_stmt = select(ServerBranchModel).where(
                    ServerBranchModel.server_id == server_id,
                    ServerBranchModel.name == branch_name,
                )
                br_row = (await session.execute(br_stmt)).scalar_one_or_none()
                if br_row is not None:
                    rt_status = str(getattr(br_row, "runtime_status", "") or "").lower()
                    if rt_status in {"running", "starting"}:
                        return True
                rt_stmt = select(ServerRuntimeModel.id).where(
                    ServerRuntimeModel.server_id == server_id,
                    ServerRuntimeModel.branch_name == branch_name,
                    ServerRuntimeModel.status.in_(("running", "starting")),
                )
                if (await session.execute(rt_stmt)).first() is not None:
                    return True
        return False

    async def plan_upgrade(
        self,
        server_id: str,
        *,
        target_mc: str,
        target_loader: LoaderRef,
        mode: str | None = None,
        branch: str | None = None,
        server_root: str | Path | None = None,
        target_install_plan: InstallPlan | None = None,
        target_lec_key: str | None = None,
        excluded_paths: Iterable[str] = (),
        keep_paths: Iterable[str] = (),
        extra_allowed_hosts: Iterable[str] = (),
        version_types: Sequence[str] = ("release",),
        operation_id: str | None = None,
        ensure_baseline_fn: Callable[[str], Awaitable[Any]] | None = None,
        current_lockfile: LockfileV21 | None = None,
    ) -> tuple[ServerUpgradeModel, CompatibilityMatrix]:
        """Adopt baseline if Simple, build hash-only matrix, and persist ``ServerUpgradeModel``."""
        segment = validate_server_segment(server_id)
        list_fn = getattr(self._upgrade_repo, "list_for_server", None)
        if callable(list_fn):
            existing_rows = await list_fn(segment)
            pinned = next(
                (r for r in existing_rows if str(getattr(r, "status", "")) == "active_pinned"),
                None,
            )
            if pinned is not None:
                raise ConflictError(
                    "An active version change is waiting for confirmation. "
                    "Confirm or roll back the previous upgrade before planning a new one."
                )
        resolved_mode = await self._resolve_server_mode(segment, mode)

        source_branch = "main"
        in_place = False
        targets_main = True
        pre_upgrade_branch: str | None = None

        if resolved_mode == "advanced":
            source_branch = (branch or "main").strip() or "main"
            if source_branch != "main":
                if server_root is not None:
                    git_info = await asyncio.to_thread(
                        self._git_branch_service.get_branch, segment, server_root, source_branch
                    )
                    if git_info is None:
                        raise NotFoundError(
                            f"Branch '{source_branch}' not found for server '{segment}'"
                        )
                targets_main = False
                is_live = await self._is_branch_online_or_locked(
                    segment, server_root, source_branch
                )
                if not is_live:
                    in_place = True
                    pre_upgrade_branch = source_branch

        if current_lockfile is None:
            if resolved_mode == "simple":
                if ensure_baseline_fn is not None:
                    await ensure_baseline_fn(segment)
                else:
                    await ensure_simple_baseline_lockfile(segment, reconcile_addons=True)
                current_lockfile = await asyncio.to_thread(self._lockfile_service.read, segment)
                if current_lockfile is None:
                    raise NotFoundError(
                        f"Authoritative host lockfile missing for Simple server '{segment}'"
                    )
            else:
                current_lockfile = await asyncio.to_thread(
                    self._read_branch_lockfile, segment, server_root, source_branch
                )

        # Never carry over a source concrete build across MC version or loader changes.
        # Build numbers for MC-scoped loaders (purpur, paper, forge, neoforge) belong to a
        # specific Minecraft version (e.g. Purpur 1.21.1 build 2329 -> HTTP 404 on 1.21.11),
        # and switching loaders invalidates any previous loader's version string.
        effective_target_loader = target_loader
        src_mc_clean = str(current_lockfile.mc or "").strip()
        tgt_mc_clean = str(target_mc or "").strip()
        src_loader_id = str(current_lockfile.loader.id or "").strip().lower()
        tgt_loader_id = str(target_loader.id or "").strip().lower()
        src_loader_ver = str(current_lockfile.loader.version or "").strip()
        tgt_loader_ver = str(target_loader.version or "").strip()
        mc_changed = bool(src_mc_clean and tgt_mc_clean and src_mc_clean != tgt_mc_clean)
        loader_changed = bool(src_loader_id and tgt_loader_id and src_loader_id != tgt_loader_id)
        is_mc_scoped_loader = tgt_loader_id in ("purpur", "paper", "forge", "neoforge")
        if target_install_plan is None and (
            not tgt_loader_ver
            or tgt_loader_ver.lower() == "latest"
            or (
                src_loader_ver
                and tgt_loader_ver == src_loader_ver
                and (loader_changed or (mc_changed and is_mc_scoped_loader))
            )
        ):
            effective_target_loader = LoaderRef(id=target_loader.id, version="latest")

        effective_lec_key = await _normalize_target_lec_key(
            target_lec_key,
            target_mc=target_mc,
            target_loader=effective_target_loader,
        )
        resolved_target_loader_version = effective_target_loader.version
        if effective_lec_key and (
            not resolved_target_loader_version
            or resolved_target_loader_version.strip().lower() == "latest"
        ):
            with contextlib.suppress(Exception):
                parsed_lec = parse_lec_key(effective_lec_key)
                if parsed_lec.version:
                    resolved_target_loader_version = parsed_lec.version
        if (
            resolved_target_loader_version
            and resolved_target_loader_version != effective_target_loader.version
        ):
            effective_target_loader = LoaderRef(
                id=effective_target_loader.id,
                version=resolved_target_loader_version,
            )

        matrix = await build_compatibility_matrix(
            current_lockfile,
            target_mc=target_mc,
            target_loader=effective_target_loader,
            modrinth_client=self._modrinth_client,
            cas=self._cas,
            target_install_plan=target_install_plan,
            excluded_paths=excluded_paths,
            keep_paths=keep_paths,
            extra_allowed_hosts=extra_allowed_hosts,
            version_types=version_types,
        )

        blockers = matrix.blockers
        if blockers:
            if all(
                b.status == MatrixStatus.BLOCKER_MANUAL_DOWNLOAD_REQUIRED
                for b in blockers
            ):
                status = "awaiting_manual_uploads"
            else:
                status = "blocked"
        else:
            status = "planned"

        plan_dict = (
            cast(dict[str, Any], target_install_plan.to_dict())
            if target_install_plan is not None
            else None
        )
        manual_blockers_list = (
            [cast(dict[str, Any], b.to_dict()) for b in target_install_plan.manual_blockers]
            if target_install_plan is not None
            else []
        )

        await self.supersede_draft_upgrades(
            segment,
            reason="operator discarded upgrade plan (superseded by newer plan)",
        )

        matrix_dict = matrix.to_dict()
        matrix_dict["branch_policy"] = {
            "source_branch": source_branch,
            "target_branch": pre_upgrade_branch,
            "in_place": in_place,
            "targets_main": targets_main,
        }

        plan_warnings: list[str] = list(matrix_dict.get("warnings") or [])
        bytecode_warnings: list[dict[str, Any]] = []

        # CV-22: Backend downgrade warning when target_mc < source_mc.
        def _mc_version_tuple(raw: str) -> tuple[int, ...] | None:
            parts = [p for p in re.split(r"[^0-9]+", str(raw or "").strip()) if p]
            if not parts:
                return None
            return tuple(int(p) for p in parts[:3])

        src_ver = _mc_version_tuple(str(current_lockfile.mc))
        tgt_ver = _mc_version_tuple(str(target_mc))
        if src_ver is not None and tgt_ver is not None and tgt_ver < src_ver:
            downgrade_msg = (
                f"Downgrading Minecraft from {current_lockfile.mc} to {target_mc} "
                "can break world NBT DataVersion or newer config schemas. Keep a backup first."
            )
            matrix_dict["downgrade_world_and_config_warning"] = downgrade_msg
            if downgrade_msg not in plan_warnings:
                plan_warnings.append(downgrade_msg)

        # MP-23 / CV-22: MR-JAR-safe bytecode version scan on kept/existing JARs.
        with contextlib.suppress(Exception):
            from app.modules.plugin.infrastructure.jar_metadata_parser import (
                detect_jar_required_java_version,
            )
            from app.modules.versioning.infrastructure.java_floor import (
                resolve_java_floor_from_mc_version,
            )

            target_java = resolve_java_floor_from_mc_version(target_mc)
            lf_by_path = {f.path: f for f in current_lockfile.files}
            srv_root_path = Path(server_root) if server_root is not None else None
            for entry in matrix.entries:
                if not entry.path.lower().endswith(".jar"):
                    continue
                if entry.action not in ("keep", "unchanged", "compatible"):
                    continue
                lf_entry = lf_by_path.get(entry.path)
                req_java: int | None = None
                if lf_entry is not None and lf_entry.sha256 and self._cas.has(lf_entry.sha256):
                    req_java = await asyncio.to_thread(
                        detect_jar_required_java_version,
                        self._cas.blob_path(lf_entry.sha256),
                    )
                elif srv_root_path is not None and (srv_root_path / entry.path).is_file():
                    req_java = await asyncio.to_thread(
                        detect_jar_required_java_version,
                        srv_root_path / entry.path,
                    )
                if req_java is not None and req_java > target_java:
                    msg = (
                        f"{entry.path} requires Java {req_java}, "
                        f"but Minecraft {target_mc} runs on Java {target_java}"
                    )
                    bytecode_warnings.append(
                        {
                            "path": entry.path,
                            "required_java": req_java,
                            "target_java": target_java,
                            "message": msg,
                        }
                    )
                    if msg not in plan_warnings:
                        plan_warnings.append(msg)

        if bytecode_warnings:
            matrix_dict["bytecode_warnings"] = bytecode_warnings
        if plan_warnings:
            matrix_dict["warnings"] = plan_warnings

        row = await self._upgrade_repo.create(
            server_id=segment,
            mode=resolved_mode,
            status=status,
            source_mc=current_lockfile.mc,
            target_mc=target_mc,
            source_loader_id=current_lockfile.loader.id,
            source_loader_version=current_lockfile.loader.version,
            target_loader_id=target_loader.id,
            target_loader_version=resolved_target_loader_version,
            target_lec_key=effective_lec_key,
            upgrade_branch=pre_upgrade_branch,
            operation_id=operation_id,
            plan_json=plan_dict,
            matrix_json=matrix_dict,
            manual_blockers_json=manual_blockers_list,
        )
        return row, matrix

    async def resolve_manual_upload(
        self,
        upgrade_id: str,
        *,
        file_id: int | None = None,
        path: str | None = None,
        data: bytes,
        server_root: str | Path | None = None,
        excluded_paths: Iterable[str] | None = None,
        keep_paths: Iterable[str] | None = None,
        extra_allowed_hosts: Iterable[str] = (),
        current_lockfile: LockfileV21 | None = None,
    ) -> ServerUpgradeModel:
        """Verify an operator manual upload, re-evaluate matrix, and clear blockers."""
        upgrade = await self._require_upgrade(upgrade_id)
        if not upgrade.plan_json:
            raise ValidationError(
                "Upgrade has no install plan for manual upload", field="plan_json"
            )

        plan = _install_plan_from_dict(upgrade.plan_json)
        updated_plan, _verified = await resolve_manual_download_upload(
            plan,
            file_id=file_id,
            path=path,
            data=data,
            cas=self._cas,
            modrinth_client=self._modrinth_client,
        )

        policy = extract_upgrade_branch_policy(upgrade.matrix_json)
        if current_lockfile is None:
            if upgrade.mode == "simple":
                current_lockfile = await asyncio.to_thread(
                    self._lockfile_service.read, upgrade.server_id
                )
            else:
                current_lockfile = await asyncio.to_thread(
                    self._read_branch_lockfile, upgrade.server_id, server_root,
                    policy["source_branch"],
                )
        if current_lockfile is None:
            raise NotFoundError(
                f"Current lockfile missing for server '{upgrade.server_id}'"
            )

        effective_excluded = (
            tuple(excluded_paths)
            if excluded_paths is not None
            else tuple((upgrade.matrix_json or {}).get("excluded_paths") or ())
        )
        effective_kept = (
            tuple(keep_paths)
            if keep_paths is not None
            else tuple((upgrade.matrix_json or {}).get("kept_paths") or ())
        )
        matrix = await build_compatibility_matrix(
            current_lockfile,
            target_mc=upgrade.target_mc,
            target_loader=LoaderRef(
                id=upgrade.target_loader_id,
                version=upgrade.target_loader_version,
            ),
            modrinth_client=self._modrinth_client,
            cas=self._cas,
            target_install_plan=updated_plan,
            excluded_paths=effective_excluded,
            keep_paths=effective_kept,
            extra_allowed_hosts=extra_allowed_hosts,
        )

        blockers = matrix.blockers
        if blockers:
            if all(
                b.status == MatrixStatus.BLOCKER_MANUAL_DOWNLOAD_REQUIRED
                for b in blockers
            ):
                new_status = "awaiting_manual_uploads"
            else:
                new_status = "blocked"
        else:
            new_status = "planned"

        updated_matrix_dict = matrix.to_dict()
        updated_matrix_dict["branch_policy"] = policy

        return await self._upgrade_repo.update_status(
            upgrade_id,
            new_status,
            plan_json=cast(dict[str, Any], updated_plan.to_dict()),
            matrix_json=updated_matrix_dict,
            manual_blockers_json=[
                cast(dict[str, Any], b.to_dict()) for b in updated_plan.manual_blockers
            ],
        )

    async def _ensure_cas_and_lec(
        self,
        matrix: CompatibilityMatrix,
        *,
        current_lockfile: LockfileV21,
        target_lec_key: str | None,
        extra_allowed_hosts: Iterable[str],
        plan: InstallPlan | None = None,
        target_mc: str | None = None,
        target_loader: LoaderRef | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
        on_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> tuple[list[LockfileFile], LecEntryMetadata | None]:
        current_by_path = {f.path: f for f in current_lockfile.files}
        plan_by_path = {f.path: f for f in plan.files} if plan is not None else {}
        target_files: list[LockfileFile] = []

        eff_mc = (target_mc or matrix.target_mc or "").strip()
        eff_loader = target_loader or matrix.target_loader
        loader_id = (eff_loader.id or "").strip().lower()
        core_label = (
            f"{loader_id.capitalize()} {eff_mc}".strip()
            if (loader_id or eff_mc)
            else "Server Core"
        )

        artifacts: list[dict[str, Any]] = []
        artifact_by_key: dict[str, dict[str, Any]] = {}

        def _register_artifact(
            key: str,
            name: str,
            kind: str,
            status: str = "pending",
            progress_pct: int = 0,
            bytes_total: int | None = None,
        ) -> dict[str, Any]:
            item: dict[str, Any] = {
                "name": name,
                "kind": kind,
                "status": status,
                "progress_pct": progress_pct,
            }
            if bytes_total is not None:
                item["bytes_total"] = int(bytes_total)
            artifacts.append(item)
            artifact_by_key[key] = item
            return item

        async def _emit_artifact_progress() -> None:
            if on_progress is None or not artifacts:
                return
            total_pct = sum(int(a.get("progress_pct", 0)) for a in artifacts)
            overall = max(0.0, min(1.0, total_pct / (len(artifacts) * 100.0)))
            with contextlib.suppress(Exception):
                await on_progress(overall, {"artifacts": [dict(a) for a in artifacts]})

        for entry in matrix.entries:
            if entry.excluded_by_operator or entry.status in (
                MatrixStatus.REMOVE,
                MatrixStatus.WARNING,
            ):
                continue
            norm_path = entry.path.replace("\\", "/").lstrip("./")
            if "/" not in norm_path and norm_path.lower().endswith(".jar"):
                continue
            leaf_name = Path(getattr(entry, "target_filename", None) or norm_path).name
            _register_artifact(
                f"addon:{entry.path}",
                leaf_name,
                "addon",
                status="pending",
                progress_pct=0,
                bytes_total=entry.target_size,
            )

        if target_lec_key:
            _register_artifact(
                "lec",
                f"Runtime Cache ({core_label})",
                "server_core",
                status="pending",
                progress_pct=0,
            )

        has_existing_root_jar = any(
            _is_root_jar_path(f.path) for f in current_lockfile.files
        )
        will_materialize_server_jar = bool(eff_mc) and (
            (
                loader_id in ("purpur", "paper")
                and (
                    self._lec_builder is not None
                    or self._download_to_cas is not download_verified_to_cas
                    or has_existing_root_jar
                )
            )
            or (
                loader_id in ("fabric", "vanilla")
                and self._download_to_cas is download_verified_to_cas
            )
        )
        if will_materialize_server_jar:
            _register_artifact(
                "server_core",
                core_label,
                "server_core",
                status="pending",
                progress_pct=0,
            )

        await _emit_artifact_progress()

        download_candidates = [
            e
            for e in matrix.entries
            if not e.excluded_by_operator
            and e.status not in (MatrixStatus.REMOVE, MatrixStatus.WARNING)
            and e.download_url
            and not (e.target_sha256 and self._cas.has(e.target_sha256))
        ]
        if on_log is not None and download_candidates:
            await on_log(
                f"Downloading {len(download_candidates)} target artifact(s)..."
            )

        for entry in matrix.entries:
            if entry.excluded_by_operator or entry.status == MatrixStatus.REMOVE:
                continue
            if entry.status == MatrixStatus.WARNING:
                continue
            norm_path = entry.path.replace("\\", "/").lstrip("./")
            if "/" not in norm_path and norm_path.lower().endswith(".jar"):
                # Root server core JARs (e.g. server.jar) are supplied by the
                # target loader / LEC build and must never be carried unchanged.
                continue

            cur_file = current_by_path.get(entry.path)
            plan_file = plan_by_path.get(entry.path)
            art_item = artifact_by_key.get(f"addon:{entry.path}")

            if (
                entry.status
                in (MatrixStatus.UNCHANGED, MatrixStatus.WARNING_UNRESOLVED_CARRIED)
                or getattr(entry, "kept_by_operator", False)
            ) and cur_file is not None:
                if not await asyncio.to_thread(self._cas.has, cur_file.sha256):
                    raise ValidationError(
                        f"Current CAS blob missing for '{cur_file.path}'",
                        field="cas",
                    )
                if art_item is not None:
                    art_item["status"] = "cached"
                    art_item["progress_pct"] = 100
                    await _emit_artifact_progress()
                if on_log is not None:
                    await on_log(f"Cached: {Path(cur_file.path).name}")
                target_files.append(cur_file)
                continue

            if entry.download_url:
                if entry.target_sha256 and await asyncio.to_thread(
                    self._cas.has, entry.target_sha256
                ):
                    sha256 = entry.target_sha256
                    sha512, sha1, size = await asyncio.to_thread(
                        self._cas_file_details, sha256, entry.target_sha512, entry.target_sha1,
                        entry.target_size,
                    )
                    if art_item is not None:
                        art_item["status"] = "cached"
                        art_item["progress_pct"] = 100
                        await _emit_artifact_progress()
                    if on_log is not None:
                        await on_log(f"Cached: {art_item['name'] if art_item else entry.path}")
                else:
                    if art_item is not None:
                        art_item["status"] = "downloading"
                        art_item["progress_pct"] = 0
                        await _emit_artifact_progress()
                    if on_log is not None:
                        dl_name = art_item["name"] if art_item else entry.path
                        await on_log(f"Downloading {dl_name}...")

                    async def _on_addon_bytes(
                        done: int,
                        total: int | None,
                        _item: dict[str, Any] | None = art_item,
                    ) -> None:
                        if _item is None:
                            return
                        _item["bytes_done"] = int(done)
                        if total and total > 0:
                            _item["bytes_total"] = int(total)
                            _item["progress_pct"] = min(99, max(1, int((done * 100) / total)))
                        await _emit_artifact_progress()

                    try:
                        verified = await self._download_to_cas(
                            entry.download_url,
                            self._cas,
                            expected_size=entry.target_size,
                            expected_sha512=entry.target_sha512,
                            expected_sha1=entry.target_sha1,
                            extra_allowed_hosts=extra_allowed_hosts,
                            on_progress=_on_addon_bytes,
                        )
                    except TypeError:
                        verified = await self._download_to_cas(
                            entry.download_url,
                            self._cas,
                            expected_size=entry.target_size,
                            expected_sha512=entry.target_sha512,
                            expected_sha1=entry.target_sha1,
                            extra_allowed_hosts=extra_allowed_hosts,
                        )
                    sha256 = verified.sha256
                    sha512 = verified.sha512
                    sha1 = verified.sha1
                    size = verified.size
                    if art_item is not None:
                        art_item["status"] = "ready"
                        art_item["progress_pct"] = 100
                        art_item["bytes_done"] = size
                        art_item["bytes_total"] = size
                        await _emit_artifact_progress()
            elif entry.target_sha256 and await asyncio.to_thread(
                self._cas.has, entry.target_sha256
            ):
                sha256 = entry.target_sha256
                sha512, sha1, size = await asyncio.to_thread(
                    self._cas_file_details, sha256, entry.target_sha512, entry.target_sha1,
                    entry.target_size,
                )
                if art_item is not None:
                    art_item["status"] = "cached"
                    art_item["progress_pct"] = 100
                    await _emit_artifact_progress()
            elif cur_file is not None and await asyncio.to_thread(self._cas.has, cur_file.sha256):
                sha256 = cur_file.sha256
                sha512 = cur_file.sha512
                sha1 = cur_file.sha1
                size = cur_file.size
                if art_item is not None:
                    art_item["status"] = "cached"
                    art_item["progress_pct"] = 100
                    await _emit_artifact_progress()
            else:
                raise ValidationError(
                    f"Missing CAS artifact and download URL for '{entry.path}'",
                    field="cas",
                )

            origin_val = (
                plan_file.origin
                if plan_file is not None
                else Origin(entry.origin)
            )
            env_server = (
                EnvServer(plan_file.env_server)
                if plan_file is not None
                else (cur_file.env_server if cur_file is not None else EnvServer.REQUIRED)
            )
            optional = (
                plan_file.optional
                if plan_file is not None
                else (cur_file.optional if cur_file is not None else False)
            )
            materialized_path = entry.path
            target_filename = getattr(entry, "target_filename", None)
            if (
                target_filename
                and isinstance(target_filename, str)
                and entry.status == MatrixStatus.CARRIED
                and not getattr(entry, "kept_by_operator", False)
            ):
                safe_leaf = Path(target_filename.replace("\\", "/")).name
                if safe_leaf.lower().endswith(".jar") and "/" in norm_path:
                    parent_dir = norm_path.rsplit("/", 1)[0]
                    materialized_path = f"{parent_dir}/{safe_leaf}"
            target_files.append(
                LockfileFile(
                    path=materialized_path,
                    sha256=sha256,
                    size=size,
                    optional=optional,
                    env_server=env_server,
                    origin=origin_val,
                    sha512=sha512,
                    sha1=sha1,
                    project_id=entry.target_project_id or entry.source_project_id,
                    version_id=entry.target_version_id or entry.source_version_id,
                )
            )

        target_lec_key = await _normalize_target_lec_key(target_lec_key)
        lec_item = artifact_by_key.get("lec")
        verified_lec = None
        if target_lec_key:
            try:
                verified_lec = await asyncio.to_thread(self._lec_store.verify_entry, target_lec_key)
            except (LecMissingError, ValidationError, OSError):
                if self._lec_builder is None:
                    raise LecMissingError(lec_key=target_lec_key) from None
            if verified_lec is None:
                if lec_item is not None:
                    lec_item["status"] = "patching"
                    lec_item["progress_pct"] = 25
                    await _emit_artifact_progress()
                if on_log is not None:
                    await on_log(f"Patching runtime cache for {target_lec_key}...")
                assert self._lec_builder is not None
                built = await self._lec_builder.ensure_lec(target_lec_key, on_log=on_log)
                verified_lec = built.metadata
                if verified_lec.lec_key != target_lec_key:
                    raise LecMissingError(lec_key=target_lec_key)
                state = "ready"
            else:
                state = "cached"
            if lec_item is not None:
                lec_item["status"] = state
                lec_item["progress_pct"] = 100
                await _emit_artifact_progress()
            if on_log is not None:
                await on_log(f"Loader Environment Cache ready for {target_lec_key}.")

        has_root_server_jar = any(_is_root_jar_path(item.path) for item in target_files)
        should_materialize_server_jar = not has_root_server_jar and will_materialize_server_jar
        core_item = artifact_by_key.get("server_core")
        if should_materialize_server_jar:
            if core_item is not None:
                core_item["status"] = "downloading"
                core_item["progress_pct"] = 0
                await _emit_artifact_progress()
            if on_log is not None:
                await on_log(f"Downloading {core_label} server core JAR...")

            async def _on_core_bytes(done: int, total: int | None) -> None:
                if core_item is None:
                    return
                core_item["bytes_done"] = int(done)
                if total and total > 0:
                    core_item["bytes_total"] = int(total)
                    core_item["progress_pct"] = min(99, max(1, int((done * 100) / total)))
                await _emit_artifact_progress()

            server_jar_entry = await self._ensure_target_server_jar(
                target_mc=eff_mc,
                target_loader=eff_loader,
                extra_allowed_hosts=extra_allowed_hosts,
                on_progress=_on_core_bytes,
            )
            if server_jar_entry is not None:
                target_files.append(server_jar_entry)
                if core_item is not None:
                    core_item["status"] = "ready"
                    core_item["progress_pct"] = 100
                    core_item["bytes_done"] = server_jar_entry.size
                    core_item["bytes_total"] = server_jar_entry.size
                    await _emit_artifact_progress()
        elif core_item is not None:
            core_item["status"] = "cached"
            core_item["progress_pct"] = 100
            await _emit_artifact_progress()

        target_files.sort(key=lambda item: item.path)
        return target_files, verified_lec

    async def _ensure_target_server_jar(
        self,
        *,
        target_mc: str,
        target_loader: LoaderRef,
        extra_allowed_hosts: Iterable[str],
        on_progress: Callable[[int, int | None], Awaitable[None]] | None = None,
    ) -> LockfileFile | None:
        loader_id = (target_loader.id or "").strip().lower()
        loader_ver = (target_loader.version or "latest").strip() or "latest"
        expected_sha256: str | None = None
        expected_size: int | None = None

        if loader_id == "purpur":
            url = (
                f"https://api.purpurmc.org/v2/purpur/"
                f"{target_mc}/{loader_ver}/download"
            )
        elif loader_id == "paper":
            resolution = await resolve_paper_build(target_mc)
            url = resolution.download_url
            expected_sha256 = resolution.sha256
            expected_size = resolution.size
        elif loader_id == "fabric":
            from app.modules.server.application.services.jar_service import (
                _resolve_download_url_async,
            )

            if loader_ver == "latest":
                candidate_urls = [await _resolve_download_url_async("fabric", target_mc)]
            else:
                installer_ver = await resolve_fabric_installer_version()
                if is_invalid_fabric_installer_version(installer_ver, loader_ver):
                    installer_ver = DEFAULT_FABRIC_INSTALLER_VERSION
                candidate_urls = [
                    f"{base_url}/v2/versions/loader/{target_mc}/{loader_ver}/{installer_ver}/server/jar"
                    for base_url in get_fabric_meta_bases(include_community_mirror=False)
                ]
        elif loader_id == "vanilla":
            from app.modules.server.application.services.jar_service import (
                _resolve_download_url_async,
            )

            url = await _resolve_download_url_async("vanilla", target_mc)
            candidate_urls = [url]
        else:
            return None

        if loader_id not in ("fabric", "vanilla"):
            candidate_urls = [url]

        effective_extra_hosts = tuple(
            dict.fromkeys(
                [
                    *extra_allowed_hosts,
                    *(
                        host
                        for host in (
                            url.split("//", 1)[-1].split("/", 1)[0]
                            for url in candidate_urls
                        )
                        if any(
                            base.endswith(f"//{host}")
                            for base in FABRIC_META_BASE_URLS
                        )
                        and host != "meta.fabricmc.net"
                    ),
                ]
            )
        )

        verified = None
        last_dl_err: Exception | None = None
        for idx, candidate_url in enumerate(candidate_urls):
            try:
                try:
                    verified = await self._download_to_cas(
                        candidate_url,
                        self._cas,
                        expected_sha256=expected_sha256,
                        expected_size=expected_size,
                        extra_allowed_hosts=effective_extra_hosts,
                        on_progress=on_progress,
                    )
                except TypeError:
                    verified = await self._download_to_cas(
                        candidate_url,
                        self._cas,
                        expected_sha256=expected_sha256,
                        expected_size=expected_size,
                        extra_allowed_hosts=effective_extra_hosts,
                    )
                break
            except (DownloadError, DownloadTimeoutError, TimeoutError, OSError) as exc:
                last_dl_err = exc
                if isinstance(exc, DownloadError) and exc.status in (400, 404):
                    raise
                if idx + 1 >= len(candidate_urls):
                    raise
        if verified is None and last_dl_err is not None:
            raise last_dl_err
        return LockfileFile(
            path="server.jar",
            sha256=verified.sha256,
            size=verified.size,
            optional=False,
            env_server=EnvServer.REQUIRED,
            origin=Origin.USER,
            sha512=verified.sha512,
            sha1=verified.sha1,
        )

    @staticmethod
    def _build_target_lockfile(
        upgrade: Any,
        *,
        current_lockfile: LockfileV21,
        target_files: list[LockfileFile],
        new_base_overrides: Mapping[str, str],
        plan: InstallPlan | None,
    ) -> LockfileV21:
        target_loader_norm = str(upgrade.target_loader_id or "").strip().lower()
        if target_loader_norm == "vanilla":
            lec_ref = None
        else:
            lec_ref = (
                LecRef(key=upgrade.target_lec_key)
                if upgrade.target_lec_key
                else current_lockfile.lec
            )
        modpack_ref = (
            ModpackRef(
                source=plan.source,
                project_id=plan.project_id,
                version_id=plan.version_id,
                version_label=plan.version_label,
                index_sha256=plan.index_sha256,
            )
            if plan is not None
            else current_lockfile.modpack
        )
        return LockfileV21(
            format=2,
            mc=upgrade.target_mc,
            loader=LoaderRef(
                id=upgrade.target_loader_id,
                version=upgrade.target_loader_version,
            ),
            base_overrides=dict(new_base_overrides),
            files=tuple(target_files),
            lec=lec_ref,
            modpack=modpack_ref,
        )

    async def prepare_advanced_upgrade_branch(
        self,
        upgrade_id: str,
        *,
        server_root: str | Path,
        target_overrides: Mapping[str, bytes] = {},
        resolved_conflicts: Mapping[str, bytes] = {},
        extra_allowed_hosts: Iterable[str] = (),
        target_slug: str | None = None,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
        on_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> ServerUpgradeModel:
        """Advanced Steps 1-4: gate blockers, materialize CAS/LEC, branch & 3-way merge."""
        upgrade = await self._require_upgrade(upgrade_id)
        if not upgrade.matrix_json:
            raise ValidationError("Upgrade has no compatibility matrix", field="matrix_json")

        matrix = CompatibilityMatrix.from_dict(upgrade.matrix_json)
        matrix.assert_no_blockers()

        policy = extract_upgrade_branch_policy(upgrade.matrix_json)
        source_branch = policy["source_branch"]
        in_place = bool(policy["in_place"])

        plan = _install_plan_from_dict(upgrade.plan_json) if upgrade.plan_json else None
        current_lockfile = await asyncio.to_thread(
            self._read_branch_lockfile, upgrade.server_id, server_root, source_branch
        )

        target_files, _ = await self._ensure_cas_and_lec(
            matrix,
            current_lockfile=current_lockfile,
            target_lec_key=upgrade.target_lec_key,
            extra_allowed_hosts=extra_allowed_hosts,
            plan=plan,
            target_mc=str(upgrade.target_mc),
            target_loader=LoaderRef(
                id=str(upgrade.target_loader_id),
                version=str(upgrade.target_loader_version),
            ),
            on_log=on_log,
            on_progress=on_progress,
        )

        if on_stage is not None:
            await on_stage("BACKUP_AND_MERGE" if policy["targets_main"] else "STAGE_FILES")

        if in_place:
            branch_name = (upgrade.upgrade_branch or source_branch).strip()
            if not branch_name or branch_name == "main":
                raise ValidationError(
                    "In-place upgrade cannot target 'main'",
                    field="branch",
                )
            existing_branch = await asyncio.to_thread(
                self._git_branch_service.get_branch, upgrade.server_id, server_root, branch_name
            )
            if existing_branch is None:
                raise NotFoundError(
                    f"Branch '{branch_name}' not found for server '{upgrade.server_id}'"
                )
            if await self._is_branch_online_or_locked(
                upgrade.server_id, server_root, branch_name
            ):
                raise BranchRuntimeActiveError(
                    f"Branch '{branch_name}' is currently online or locked. "
                    "Stop the branch first or re-plan to spawn a new staging branch.",
                    details={"branch": branch_name, "reason": "branch_runtime_active"},
                )
            branch_info = existing_branch
            if branch_info.worktree_path is None:
                raise ConflictError(f"Branch '{branch_name}' has no active worktree")
            ours_source = branch_info.worktree_path
            commit_message = (
                f"Upgrade branch '{branch_name}' to "
                f"{upgrade.target_loader_id} {upgrade.target_mc}"
            )
        else:
            branch_name = upgrade.upgrade_branch
            if not branch_name or "/" in branch_name:
                slug = _sanitize_upgrade_slug(target_slug or upgrade.target_mc).lstrip("._-")
                if not slug:
                    slug = "target"
                base_branch = f"upgrade-{slug}"[:63].rstrip("._-")
                branch_name = base_branch
                suffix_idx = 0
                while await asyncio.to_thread(
                    self._git_branch_service.get_branch, upgrade.server_id, server_root, branch_name
                ) is not None or await self._branch_row_exists(
                    upgrade.server_id, branch_name
                ):
                    suffix_idx += 1
                    short_tag = (
                        re.sub(r"[^a-zA-Z0-9]", "", upgrade.id)[:4]
                        if suffix_idx == 1
                        else str(suffix_idx)
                    ) or str(suffix_idx)
                    branch_name = (
                        f"{base_branch[: 62 - len(short_tag)].rstrip('._-')}-{short_tag}"
                    )

            existing_branch = await asyncio.to_thread(
                self._git_branch_service.get_branch, upgrade.server_id, server_root, branch_name
            )
            if existing_branch is None:
                branch_info = await run_thread_shielded(
                    partial(
                        self._git_branch_service.create_branch,
                        upgrade.server_id,
                        server_root,
                        branch_name,
                        start_point=source_branch,
                    )
                )
            else:
                branch_info = existing_branch

            if branch_info.worktree_path is None:
                raise ConflictError(f"Branch '{branch_name}' has no active worktree")

            src_branch = await asyncio.to_thread(
                self._git_branch_service.get_branch, upgrade.server_id, server_root, source_branch
            )
            ours_source = (
                src_branch.worktree_path
                if src_branch is not None and src_branch.worktree_path is not None
                else branch_info.worktree_path
            )
            commit_message = (
                f"Prepare upgrade to {upgrade.target_mc}"
                if source_branch == "main"
                else (
                    f"Prepare upgrade off '{source_branch}' to "
                    f"{upgrade.target_loader_id} {upgrade.target_mc}"
                )
            )

        def _merge_and_stage_configs() -> Any:
            ours_files = _collect_class_b_from_dir(ours_source)
            merge_result = merge_upgrade_configs(
                cas=self._cas,
                current_lockfile=current_lockfile,
                ours_files=ours_files,
                theirs_overrides=target_overrides,
                resolved_conflicts=resolved_conflicts,
            )
            worktree = branch_info.worktree_path
            if any(_is_root_jar_path(item.path) for item in target_files):
                for root_entry in worktree.iterdir():
                    if (
                        root_entry.is_file()
                        and not root_entry.is_symlink()
                        and root_entry.name.lower().endswith(".jar")
                    ):
                        root_entry.unlink()
            for relpath, content in sorted(merge_result.merged_files.items()):
                _write_safe_file(worktree, relpath, content)
            for relpath in merge_result.deleted_files:
                candidate = worktree / relpath
                if candidate.exists() and not candidate.is_symlink():
                    candidate.unlink()

            target_lockfile = self._build_target_lockfile(
                upgrade,
                current_lockfile=current_lockfile,
                target_files=target_files,
                new_base_overrides=merge_result.new_base_overrides,
                plan=plan,
            )
            _write_safe_file(worktree, "onx-jars.lock.json", dump_lockfile(target_lockfile))
            return merge_result

        merge_result = await run_thread_shielded(_merge_and_stage_configs)

        updated_matrix_json = dict(upgrade.matrix_json)
        updated_matrix_json["branch_policy"] = {
            **policy,
            "target_branch": branch_name,
        }

        if merge_result.status == "needs_resolution":
            updated_matrix_json["merge_conflicts"] = [c.to_dict() for c in merge_result.conflicts]
            return await self._upgrade_repo.update_status(
                upgrade_id,
                "needs_resolution",
                upgrade_branch=branch_name,
                matrix_json=updated_matrix_json,
            )
        updated_matrix_json.pop("merge_conflicts", None)

        try:
            commit_res = await run_thread_shielded(
                partial(
                    self._git_save_service.save,
                    upgrade.server_id,
                    server_root,
                    branch_name,
                    commit_message,
                    strict_config_parse=False,
                )
            )
            head_commit_id: str | None = commit_res.commit_id
        except ConflictError as exc:
            if "no changes to commit" not in str(exc).lower():
                raise
            head_commit_id = branch_info.sha

        await self._upsert_server_branch_row(
            server_id=upgrade.server_id,
            branch_name=branch_name,
            head_commit_id=head_commit_id,
        )
        return await self._upgrade_repo.update_status(
            upgrade_id,
            "applying" if upgrade.status == "applying" else "staging",
            upgrade_branch=branch_name,
            target_main_sha=head_commit_id,
            matrix_json=updated_matrix_json,
            error_code=None,
            error_message=None,
        )

    async def _branch_row_exists(self, server_id: str, branch_name: str) -> bool:
        session_factory = getattr(self._upgrade_repo, "_session_factory", None)
        if session_factory is None:
            return False
        from sqlalchemy import select

        from app.modules.versioning.infrastructure.models import ServerBranchModel

        async with session_factory() as session:
            stmt = select(ServerBranchModel.id).where(
                ServerBranchModel.server_id == server_id,
                ServerBranchModel.name == branch_name,
            )
            return (await session.execute(stmt)).scalar_one_or_none() is not None

    async def _upsert_server_branch_row(
        self,
        *,
        server_id: str,
        branch_name: str,
        head_commit_id: str | None,
    ) -> None:
        upsert_hook = getattr(self._upgrade_repo, "upsert_branch_row", None)
        if callable(upsert_hook):
            await upsert_hook(server_id, branch_name, head_commit_id)
            return
        session_factory = getattr(self._upgrade_repo, "_session_factory", None)
        if session_factory is None:
            return
        from sqlalchemy import select

        from app.modules.versioning.infrastructure.models import ServerBranchModel

        async with session_factory() as session:
            stmt = select(ServerBranchModel).where(
                ServerBranchModel.server_id == server_id,
                ServerBranchModel.name == branch_name,
            )
            existing = (await session.execute(stmt)).scalar_one_or_none()
            if existing is None:
                session.add(
                    ServerBranchModel(
                        id=str(uuid.uuid4()),
                        server_id=server_id,
                        name=branch_name,
                        head_commit_id=head_commit_id,
                        status="created",
                        is_protected=False,
                        runtime_status="stopped",
                    )
                )
            else:
                if head_commit_id is not None:
                    existing.head_commit_id = head_commit_id
            await session.commit()

    async def start_advanced_upgrade_test(
        self,
        upgrade_id: str,
        *,
        server_root: str | Path,
        start_request_kwargs: Mapping[str, Any] = {},
    ) -> BranchStartResult:
        """Advanced Steps 5-6: clone disposable Class-E template and start branch test container."""
        upgrade = await self._require_upgrade(upgrade_id)
        if upgrade.status == "needs_resolution":
            raise MergeConflictError(
                "Cannot start upgrade test while config conflicts remain unresolved"
            )
        if not upgrade.upgrade_branch:
            raise ValidationError("Upgrade has no prepared branch", field="upgrade_branch")
        if self._branch_runtime_service is None:
            raise ValidationError(
                "BranchRuntimeService is required to start upgrade test",
                field="branch_runtime_service",
            )
        if bool(start_request_kwargs.get("force_upgrade_world")) and not is_forward_mc_upgrade(
            upgrade.source_mc, upgrade.target_mc
        ):
            raise ValidationError(
                "World chunk verification (--forceUpgrade) is only supported "
                "for forward Minecraft version upgrades.",
                field="force_upgrade_world",
            )

        branch = await asyncio.to_thread(
            self._git_branch_service.get_branch,
            upgrade.server_id, server_root, upgrade.upgrade_branch,
        )
        if branch is None or branch.worktree_path is None:
            raise NotFoundError(f"Upgrade branch '{upgrade.upgrade_branch}' worktree not found")
        await asyncio.to_thread(assert_tree_ready_for_upgrade_export, branch.worktree_path)

        template_id = f"upg-{upgrade.id[:8]}-{uuid.uuid4().hex[:6]}"

        async def _prepare_template() -> None:
            async with self._session_factory() as session:
                await self._data_template_service.clone(
                    upgrade.server_id,
                    server_root,
                    template_id,
                    source_commit_sha=upgrade.target_main_sha or branch.sha,
                    source_branch_name=upgrade.upgrade_branch,
                    session=session,
                )
                await session.commit()

        try:
            await _finish_before_cancelling(_prepare_template())
        except asyncio.CancelledError:
            await _finish_before_cancelling(
                self._remove_disposable_template(upgrade.server_id, template_id)
            )
            raise

        req_kwargs: dict[str, Any] = {
            "server_id": upgrade.server_id,
            "server_root": server_root,
            "branch_name": upgrade.upgrade_branch,
            "server_type": upgrade.target_loader_id,
            "minecraft_version": upgrade.target_mc,
            "server_mode": "advanced",
            "commit_sha": upgrade.target_main_sha or branch.sha,
            "data_template_id": template_id,
            **dict(start_request_kwargs),
        }
        try:
            start_res = await self._branch_runtime_service.start_branch_runtime(
                BranchStartRequest(**req_kwargs)
            )
        except BaseException:
            await _finish_before_cancelling(
                self._remove_disposable_template(upgrade.server_id, template_id)
            )
            raise
        await self._upgrade_repo.update_status(
            upgrade_id,
            "applying" if upgrade.status == "applying" else "testing",
            data_template_id=template_id,
        )
        return start_res

    async def _resolve_server_root(
        self, server_id: str, server_root: str | Path | None = None
    ) -> Path | None:
        if server_root is not None:
            return Path(os.path.abspath(str(server_root)))
        if self._session_factory is not None:
            with contextlib.suppress(Exception):
                from app.modules.server.infrastructure.models import ServerModel

                async with self._session_factory() as session:
                    srv = await session.get(ServerModel, server_id)
                    raw_root = getattr(srv, "root_path", None) if srv is not None else None
                    if raw_root:
                        return Path(os.path.abspath(str(raw_root)))
        return None

    async def _cleanup_upgrade_staging_dir(self, server_id: str, upgrade_id: str) -> None:
        with contextlib.suppress(Exception):
            segment = validate_server_segment(server_id)
            staging_dir = self._layout.root / "staging" / "upgrades" / segment / upgrade_id
            if staging_dir.exists() and not staging_dir.is_symlink():
                await run_thread_shielded(partial(shutil.rmtree, staging_dir, ignore_errors=True))

    async def _unlink_pre_upgrade_lockfile(self, server_id: str, upgrade_id: str) -> None:
        with contextlib.suppress(Exception):
            backup_lock_path = self._pre_upgrade_lockfile_backup_path(server_id, upgrade_id)
            if backup_lock_path.exists() and not backup_lock_path.is_symlink():
                await asyncio.to_thread(backup_lock_path.unlink)

    async def _unpin_class_c_snapshot(
        self,
        server_id: str,
        snapshot_id: str | None,
        *,
        refresh_service: Any = None,
    ) -> None:
        if not snapshot_id:
            return
        class_c = (
            getattr(refresh_service, "_class_c", None) if refresh_service is not None else None
        )
        unpin_fn = getattr(class_c, "unpin_snapshot", None) if class_c is not None else None
        if callable(unpin_fn):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(unpin_fn, server_id, snapshot_id)
            return
        with contextlib.suppress(Exception):
            from app.modules.versioning.infrastructure.class_c_snapshot import (
                ClassCSnapshotService,
            )

            await asyncio.to_thread(
                ClassCSnapshotService(self._layout).unpin_snapshot, server_id, snapshot_id
            )

    async def _cleanup_ephemeral_upgrade_branch(
        self,
        server_id: str,
        server_root: str | Path | None,
        upgrade: Any,
    ) -> None:
        """Delete an ephemeral ``upgrade-*`` branch + worktree ONLY when ``in_place=False``."""
        branch_name = str(getattr(upgrade, "upgrade_branch", None) or "").strip()
        if not branch_name or not branch_name.startswith("upgrade-"):
            return
        policy = extract_upgrade_branch_policy(getattr(upgrade, "matrix_json", None))
        if policy.get("in_place"):
            return
        resolved_root = await self._resolve_server_root(server_id, server_root)
        if resolved_root is None:
            return
        if self._branch_runtime_service is not None:
            with contextlib.suppress(Exception):
                await self._branch_runtime_service.stop_branch_runtime(
                    server_id, resolved_root, branch_name
                )
        with contextlib.suppress(Exception):
            await run_thread_shielded(
                partial(
                    self._git_branch_service.delete_branch,
                    server_id,
                    resolved_root,
                    branch_name,
                    force=True,
                    force_worktree=True,
                )
            )
        if self._session_factory is not None:
            with contextlib.suppress(Exception):
                async with self._session_factory() as session:
                    await session.execute(
                        delete(ServerBranchModel).where(
                            ServerBranchModel.server_id == server_id,
                            ServerBranchModel.name == branch_name,
                        )
                    )
                    await session.commit()

    async def _discard_disposable_template(
        self,
        server_id: str,
        server_root: str | Path,
        upgrade: Any,
    ) -> None:
        if self._branch_runtime_service is not None and upgrade.upgrade_branch:
            with contextlib.suppress(NotFoundError, ConflictError):
                await self._branch_runtime_service.stop_branch_runtime(
                    server_id,
                    server_root,
                    upgrade.upgrade_branch,
                )

        if upgrade.data_template_id:
            await self._remove_disposable_template(server_id, upgrade.data_template_id)
            await self._upgrade_repo.update_status(
                upgrade.id,
                upgrade.status,
                data_template_id=None,
            )

    async def _remove_disposable_template(self, server_id: str, template_id: str) -> None:
        template_dir = self._layout.data_templates_dir(server_id) / template_id
        if template_dir.exists() and not template_dir.is_symlink():
            await run_thread_shielded(partial(shutil.rmtree, template_dir, ignore_errors=True))
        async with self._session_factory() as session:
            await session.execute(
                delete(ServerDataTemplateModel).where(ServerDataTemplateModel.id == template_id)
            )
            await session.commit()

    async def _reclaim_orphaned_until_confirm_journals(
        self,
        server_id: str,
        *,
        refresh_service: LiveRefreshService,
    ) -> None:
        """Reclaim orphaned journals when no active_pinned upgrade owns them."""
        list_fn = getattr(self._upgrade_repo, "list_for_server", None)
        upgrade_rows = await list_fn(server_id) if callable(list_fn) else []
        pinned_rows = [
            r for r in upgrade_rows if str(getattr(r, "status", "")) == "active_pinned"
        ]
        pinned_journal_ids = {
            str(r.journal_id) for r in pinned_rows if getattr(r, "journal_id", None)
        }
        has_active_pinned = bool(pinned_rows)

        journal_repo = refresh_service._repository
        retained_list = [
            r
            for r in await journal_repo.list_retained_previous_trees()
            if r.server_id == server_id
        ]
        active_journal = None
        get_active_fn = getattr(journal_repo, "get_active_for_server", None)
        if callable(get_active_fn):
            active_journal = await get_active_fn(server_id)

        candidates_by_id: dict[str, Any] = {r.journal_id: r for r in retained_list}
        if active_journal is not None and active_journal.journal_id not in candidates_by_id:
            candidates_by_id[active_journal.journal_id] = active_journal

        for record in candidates_by_id.values():
            phase_str = str(getattr(record, "phase", "") or "").upper()
            # Never destroy a ROLLBACK_REQUIRED journal or an active in-flight upgrade!
            if phase_str == "ROLLBACK_REQUIRED":
                continue
            if not getattr(record, "terminal", True) and phase_str not in (
                "READY",
                "CONFIRMED",
                "FAILED_CLEAN",
                "ROLLED_BACK",
            ):
                continue
            if has_active_pinned and (
                not pinned_journal_ids or record.journal_id in pinned_journal_ids
            ):
                # A real active_pinned upgrade still awaits confirmation/rollback.
                continue

            paths_to_check: list[str] = []
            primary = record.staging_path if record.used_exchange else record.previous_path
            if primary:
                paths_to_check.append(primary)
            if record.previous_path and record.previous_path not in paths_to_check:
                paths_to_check.append(record.previous_path)

            for raw_candidate in paths_to_check:
                try:
                    path = refresh_service._orchestrator._path_guard.validate_swap_path(
                        record.server_id,
                        raw_candidate,
                        field="previous_path",
                        live_root=getattr(record, "live_path", None),
                    )
                except ValidationError:
                    continue
                if os.path.lexists(path):
                    if path.is_symlink() or not path.is_dir():
                        raise ValidationError(
                            "Retained previous tree is not a plain directory",
                            field="previous_path",
                            details={"path": str(path)[:256]},
                        )
                    await run_thread_shielded(partial(shutil.rmtree, path))

            if getattr(record, "previous_tree_retained", False):
                with contextlib.suppress(Exception):
                    await journal_repo.mark_previous_tree_cleaned(record.journal_id)

            if not getattr(record, "terminal", True):
                with contextlib.suppress(Exception):
                    await journal_repo.transition(
                        record.journal_id,
                        fencing_token=record.fencing_token,
                        phase="FAILED_CLEAN",
                        error=getattr(record, "error", None)
                        or "Auto-reclaimed orphaned journal before upgrade",
                    )

            class_c_id = getattr(record, "class_c_snapshot_id", None)
            if class_c_id and hasattr(refresh_service, "_class_c"):
                unpin_fn = getattr(refresh_service._class_c, "unpin_snapshot", None)
                if callable(unpin_fn):
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(unpin_fn, server_id, class_c_id)

    async def apply_advanced_upgrade_to_live(
        self,
        upgrade_id: str,
        *,
        server_root: str | Path,
        refresh_service: LiveRefreshService,
        health_gate: UpgradeHealthGateEvaluator | None = None,
        run_health_gate: bool = True,
        deployed_lockfile: LockfileV21 | None = None,
        target_lockfile: LockfileV21 | None = None,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
        on_backup_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
        export_bytes: int = 1,
        backup_bytes: int = 0,
        class_c_snapshot_bytes: int = 0,
    ) -> LiveRefreshResult:
        """Advanced Steps 8-11: discard test template, quiesce+backup BEFORE merge, gate."""
        upgrade = await self._require_upgrade(upgrade_id)
        policy = extract_upgrade_branch_policy(upgrade.matrix_json)
        if not policy["targets_main"]:
            raise ValidationError(
                "Branch-scoped upgrades cannot be applied directly to live 'main'. "
                "Merge the branch into 'main' explicitly when ready.",
                field="targets_main",
            )
        if upgrade.status == "needs_resolution":
            raise MergeConflictError(
                "Cannot apply upgrade to live while config conflicts remain unresolved"
            )
        if not upgrade.upgrade_branch:
            raise ValidationError("Upgrade has no prepared branch", field="upgrade_branch")

        branch = await asyncio.to_thread(
            self._git_branch_service.get_branch,
            upgrade.server_id, server_root, upgrade.upgrade_branch,
        )
        if branch is None or branch.worktree_path is None:
            raise NotFoundError(f"Upgrade branch '{upgrade.upgrade_branch}' worktree not found")

        # CV-20 / MP-18: Preflight dirty worktree, conflict markers, and unresolved
        # ${ONX_SECRET_*} placeholders BEFORE stopping the live server or running Tier-1 backup.
        is_dirty = await asyncio.to_thread(
            self._git_branch_service.has_uncommitted_changes,
            upgrade.server_id,
            server_root,
            upgrade.upgrade_branch,
        )
        if is_dirty:
            raise ConflictError(
                f"Upgrade branch '{upgrade.upgrade_branch}' has uncommitted changes. "
                "Save or discard them before applying to live."
            )
        await asyncio.to_thread(assert_tree_ready_for_upgrade_export, branch.worktree_path)
        stage_exporter = getattr(refresh_service, "_stage_export", None)
        preflight_secrets = getattr(stage_exporter, "assert_no_unresolved_secrets", None)
        if callable(preflight_secrets) and branch.sha:
            await asyncio.to_thread(
                preflight_secrets,
                upgrade.server_id,
                Path(os.path.abspath(str(server_root))),
                branch.sha,
            )

        if on_stage is not None:
            await on_stage("BACKUP_AND_MERGE")
        await self._discard_disposable_template(upgrade.server_id, server_root, upgrade)

        main_branch = await asyncio.to_thread(
            self._git_branch_service.get_branch, upgrade.server_id, server_root, "main"
        )
        if main_branch is None or not main_branch.sha:
            raise NotFoundError(f"Branch 'main' not found for server '{upgrade.server_id}'")
        previous_main_sha = main_branch.sha

        if deployed_lockfile is None:
            deployed_lockfile = await asyncio.to_thread(
                self._read_main_lockfile, upgrade.server_id, server_root
            )
        if target_lockfile is None:
            wt_lock_path = branch.worktree_path / "onx-jars.lock.json"
            if wt_lock_path.is_file() and not wt_lock_path.is_symlink():
                target_lockfile = await asyncio.to_thread(
                    lambda: parse_lockfile(wt_lock_path.read_bytes())
                )

        live_dir = Path(os.path.abspath(str(server_root)))
        staging_dir = live_dir.with_name(f"{live_dir.name}.staging")

        def _merge_upgrade_into_main(_journal: RefreshJournalRecord) -> str:
            try:
                runner = self._git_branch_service.open_runner(upgrade.server_id, server_root)
                upg_ref = f"refs/heads/{upgrade.upgrade_branch}"
                is_anc = runner.run(
                    "merge-base",
                    "--is-ancestor",
                    upg_ref,
                    previous_main_sha,
                    check=False,
                )
                if is_anc.returncode == 0:
                    return previous_main_sha
                same_tree = runner.run(
                    "diff",
                    "--quiet",
                    previous_main_sha,
                    upg_ref,
                    check=False,
                )
                if same_tree.returncode == 0:
                    return previous_main_sha
            except Exception:
                pass
            merge_res = self._git_merge_service.merge(
                upgrade.server_id,
                server_root,
                "main",
                [previous_main_sha, upgrade.upgrade_branch],
                f"Apply upgrade {upgrade.id} ({upgrade.target_mc})",
            )
            return merge_res.commit_id

        req = LiveRefreshRequest(
            server_id=upgrade.server_id,
            live_dir=live_dir,
            staging_dir=staging_dir,
            export_bytes=export_bytes,
            backup_bytes=backup_bytes,
            class_c_snapshot_bytes=class_c_snapshot_bytes,
            retention_policy=RETENTION_UNTIL_CONFIRM,
            previous_main_sha=previous_main_sha,
            target_main_sha="",
            deployed_lockfile=deployed_lockfile,
            target_lockfile=target_lockfile,
            force_full_upgrade_path=True,
            run_health_gate=run_health_gate,
        )
        await self._reclaim_orphaned_until_confirm_journals(
            upgrade.server_id, refresh_service=refresh_service
        )
        if on_log is not None:
            await on_log("Creating pre-upgrade backup & merging upgrade branch into main...")
        try:
            res = await refresh_service.refresh(
                req,
                pre_stage_hook=lambda journal: run_thread_shielded(
                    partial(_merge_upgrade_into_main, journal)
                ),
                health_gate=health_gate,
                on_stage=on_stage,
                on_backup_progress=on_backup_progress,
                on_log=on_log,
            )
        except MergeConflictError as exc:
            conflict_items = list(getattr(exc, "conflicts", None) or [])
            if not conflict_items and isinstance(getattr(exc, "details", None), Mapping):
                raw_c = exc.details.get("conflicts")
                if isinstance(raw_c, list):
                    conflict_items = raw_c
            updated_mx = dict(upgrade.matrix_json or {})
            updated_mx["merge_conflicts"] = conflict_items
            await self._upgrade_repo.update_status(
                upgrade_id,
                "needs_resolution",
                matrix_json=updated_mx,
            )
            raise
        except BaseException:
            await self._unpin_pre_upgrade_backup(upgrade.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                upgrade.server_id,
                upgrade.class_c_snapshot_id,
                refresh_service=refresh_service,
            )
            await self._unlink_pre_upgrade_lockfile(upgrade.server_id, upgrade.id)
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
            raise

        if res.rolled_back:
            error_code, diag = _build_rollback_diagnostic(upgrade, res)
            await self._upgrade_repo.update_status(
                upgrade_id,
                "rolled_back",
                journal_id=res.journal.journal_id,
                previous_main_sha=previous_main_sha,
                target_main_sha=res.journal.target_main_sha,
                pre_upgrade_backup_id=res.pre_upgrade_backup_id,
                class_c_snapshot_id=res.class_c_snapshot_id,
                pinned_until_confirm=False,
                health_gate_passed=False,
                rolled_back_at=_utcnow(),
                error_code=error_code,
                error_message=diag,
            )
            await self._unpin_pre_upgrade_backup(res.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                upgrade.server_id,
                res.class_c_snapshot_id,
                refresh_service=refresh_service,
            )
            await self._unlink_pre_upgrade_lockfile(upgrade.server_id, upgrade.id)
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
        else:
            updated_mx = dict(upgrade.matrix_json or {})
            updated_mx.pop("merge_conflicts", None)
            if not run_health_gate:
                updated_mx["health_gate_skipped"] = True
            else:
                updated_mx.pop("health_gate_skipped", None)
            await self._upgrade_repo.update_status(
                upgrade_id,
                "active_pinned",
                journal_id=res.journal.journal_id,
                previous_main_sha=previous_main_sha,
                target_main_sha=res.journal.target_main_sha,
                pre_upgrade_backup_id=res.pre_upgrade_backup_id,
                class_c_snapshot_id=res.class_c_snapshot_id,
                pinned_until_confirm=True,
                health_gate_passed=bool(run_health_gate),
                matrix_json=updated_mx,
            )
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
        return res

    async def execute_simple_upgrade(
        self,
        upgrade_id: str,
        *,
        server_root: str | Path,
        refresh_service: LiveRefreshService,
        health_gate: UpgradeHealthGateEvaluator | None = None,
        run_health_gate: bool = True,
        target_overrides: Mapping[str, bytes] = {},
        resolved_conflicts: Mapping[str, bytes] = {},
        extra_allowed_hosts: Iterable[str] = (),
        panel_properties: Mapping[str, str] = {},
        jvm_args: str = "",
        secrets: Mapping[str, str] = {},
        ensure_baseline_fn: Callable[[str], Awaitable[Any]] | None = None,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        on_log: Callable[[str], Awaitable[None]] | None = None,
        on_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
        on_backup_progress: Callable[[float, dict[str, Any]], Awaitable[None]] | None = None,
        export_bytes: int = 1,
        backup_bytes: int = 0,
        class_c_snapshot_bytes: int = 0,
    ) -> LiveRefreshResult:
        """Simple Mode 5-step crash-safe staging swap with authoritative host lockfile."""
        upgrade = await self._require_upgrade(upgrade_id)
        if not upgrade.matrix_json:
            raise ValidationError("Upgrade has no compatibility matrix", field="matrix_json")

        matrix = CompatibilityMatrix.from_dict(upgrade.matrix_json)
        matrix.assert_no_blockers()

        if on_log is not None:
            await on_log("Verifying baseline lockfile...")
        adopter = ensure_baseline_fn or ensure_simple_baseline_lockfile
        await adopter(upgrade.server_id)
        previous_lockfile = await asyncio.to_thread(
            self._lockfile_service.read, upgrade.server_id
        )
        if previous_lockfile is None:
            raise NotFoundError(
                f"Authoritative host lockfile missing for Simple server '{upgrade.server_id}'"
            )

        if not panel_properties:
            from app.modules.versioning.infrastructure.runtime_adapters import (
                _read_panel_properties,
            )

            panel_properties = await asyncio.to_thread(_read_panel_properties, Path(server_root))

        # Enforce Class-D RCON keys so upgrades never propagate enable-rcon=false
        panel_properties = dict(panel_properties or {})
        panel_properties["enable-rcon"] = "true"
        if not str(panel_properties.get("rcon.port", "")).strip():
            panel_properties["rcon.port"] = "25575"
        if not str(panel_properties.get("rcon.password", "")).strip():
            from app.modules.server.application.services.jar_service import (
                generate_rcon_password,
            )

            panel_properties["rcon.password"] = generate_rcon_password()

        plan = _install_plan_from_dict(upgrade.plan_json) if upgrade.plan_json else None
        target_files, verified_lec = await self._ensure_cas_and_lec(
            matrix,
            current_lockfile=previous_lockfile,
            target_lec_key=upgrade.target_lec_key,
            extra_allowed_hosts=extra_allowed_hosts,
            plan=plan,
            target_mc=str(upgrade.target_mc),
            target_loader=LoaderRef(
                id=str(upgrade.target_loader_id),
                version=str(upgrade.target_loader_version),
            ),
            on_log=on_log,
            on_progress=on_progress,
        )

        if on_stage is not None:
            await on_stage("BACKUP_AND_MERGE")
        if on_log is not None:
            await on_log("Merging server configurations & saving pre-upgrade lockfile...")
        live_dir = Path(os.path.abspath(str(server_root)))
        ours_files = await asyncio.to_thread(_collect_class_b_from_dir, live_dir)
        merge_result = await asyncio.to_thread(
            merge_upgrade_configs,
            cas=self._cas,
            current_lockfile=previous_lockfile,
            ours_files=ours_files,
            theirs_overrides=target_overrides,
            resolved_conflicts=resolved_conflicts,
        )
        if merge_result.status == "needs_resolution":
            conflicts_payload = [c.to_dict() for c in merge_result.conflicts]
            updated_mx = dict(upgrade.matrix_json or {})
            updated_mx["merge_conflicts"] = conflicts_payload
            await self._upgrade_repo.update_status(
                upgrade_id,
                "needs_resolution",
                matrix_json=updated_mx,
            )
            raise MergeConflictError(
                conflicts=conflicts_payload,
                warnings=list(merge_result.warnings),
            )

        target_lockfile = self._build_target_lockfile(
            upgrade,
            current_lockfile=previous_lockfile,
            target_files=target_files,
            new_base_overrides=merge_result.new_base_overrides,
            plan=plan,
        )
        backup_lock_path = self._pre_upgrade_lockfile_backup_path(
            upgrade.server_id, upgrade.id
        )
        backup_lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        await asyncio.to_thread(
            atomic_write_private,
            backup_lock_path,
            dump_lockfile(previous_lockfile),
            mode=0o600,
            fsync_parent=True,
        )

        exporter = SimpleStagingExporter(
            self._layout,
            target_lockfile=target_lockfile,
            merged_class_b=merge_result.merged_files,
            deleted_class_b=merge_result.deleted_files,
            cas=self._cas,
            lec_store=self._lec_store,
            verified_lec=verified_lec,
            panel_properties=panel_properties,
            jvm_args=jvm_args,
            secrets=secrets,
        )
        staging_dir = live_dir.with_name(f"{live_dir.name}.staging")
        req = LiveRefreshRequest(
            server_id=upgrade.server_id,
            live_dir=live_dir,
            staging_dir=staging_dir,
            export_bytes=export_bytes,
            backup_bytes=backup_bytes,
            class_c_snapshot_bytes=class_c_snapshot_bytes,
            retention_policy=RETENTION_UNTIL_CONFIRM,
            deployed_lockfile=previous_lockfile,
            target_lockfile=target_lockfile,
            force_full_upgrade_path=True,
            run_health_gate=run_health_gate,
        )

        try:
            await self._reclaim_orphaned_until_confirm_journals(
                upgrade.server_id, refresh_service=refresh_service
            )
            if on_log is not None:
                await on_log("Creating pre-upgrade backup & Class-C snapshot...")
            res = await refresh_service.refresh(
                req,
                health_gate=health_gate,
                stage_export=exporter,
                on_stage=on_stage,
                on_backup_progress=on_backup_progress,
                on_log=on_log,
            )
        except BaseException:
            await asyncio.to_thread(
                self._lockfile_service.write, upgrade.server_id, previous_lockfile
            )
            await self._unpin_pre_upgrade_backup(upgrade.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                upgrade.server_id,
                upgrade.class_c_snapshot_id,
                refresh_service=refresh_service,
            )
            await self._unlink_pre_upgrade_lockfile(upgrade.server_id, upgrade.id)
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
            raise

        if res.rolled_back:
            await asyncio.to_thread(
                self._lockfile_service.write, upgrade.server_id, previous_lockfile
            )
            error_code, diag = _build_rollback_diagnostic(upgrade, res)
            await self._upgrade_repo.update_status(
                upgrade_id,
                "rolled_back",
                journal_id=res.journal.journal_id,
                pre_upgrade_backup_id=res.pre_upgrade_backup_id,
                class_c_snapshot_id=res.class_c_snapshot_id,
                pinned_until_confirm=False,
                health_gate_passed=False,
                rolled_back_at=_utcnow(),
                error_code=error_code,
                error_message=diag,
            )
            await self._unpin_pre_upgrade_backup(res.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                upgrade.server_id,
                res.class_c_snapshot_id,
                refresh_service=refresh_service,
            )
            await self._unlink_pre_upgrade_lockfile(upgrade.server_id, upgrade.id)
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
        else:
            await asyncio.to_thread(
                self._lockfile_service.write, upgrade.server_id, target_lockfile
            )
            updated_mx = dict(upgrade.matrix_json or {})
            updated_mx.pop("merge_conflicts", None)
            if not run_health_gate:
                updated_mx["health_gate_skipped"] = True
            else:
                updated_mx.pop("health_gate_skipped", None)
            await self._upgrade_repo.update_status(
                upgrade_id,
                "active_pinned",
                journal_id=res.journal.journal_id,
                pre_upgrade_backup_id=res.pre_upgrade_backup_id,
                class_c_snapshot_id=res.class_c_snapshot_id,
                pinned_until_confirm=True,
                health_gate_passed=bool(run_health_gate),
                matrix_json=updated_mx,
            )
            await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)
        return res

    async def confirm_upgrade_and_unpin(
        self,
        upgrade_id: str,
        *,
        refresh_service: LiveRefreshService,
        server_root: str | Path | None = None,
    ) -> ServerUpgradeModel:
        """Confirm upgrade, unpinning backup + Class-C snapshot and deleting previous tree."""
        upgrade = await self._require_upgrade(upgrade_id)
        if not upgrade.journal_id:
            raise ValidationError("Upgrade has no refresh journal id", field="journal_id")

        await refresh_service.confirm_upgrade_unpin(
            upgrade.server_id, upgrade.journal_id
        )
        await self._unlink_pre_upgrade_lockfile(upgrade.server_id, upgrade.id)
        await self._cleanup_ephemeral_upgrade_branch(
            upgrade.server_id, server_root, upgrade
        )
        await self._cleanup_upgrade_staging_dir(upgrade.server_id, upgrade.id)

        return await self._upgrade_repo.update_status(
            upgrade_id,
            "confirmed",
            pinned_until_confirm=False,
            confirmed_at=_utcnow(),
        )

    async def supersede_draft_upgrades(
        self,
        server_id: str,
        *,
        exclude_upgrade_id: str | None = None,
        reason: str = "operator discarded upgrade plan",
        server_root: str | Path | None = None,
    ) -> int:
        """Close any stale pre-apply draft/staging/testing rows for ``server_id``.

        Never touches ``active_pinned`` or ``applying`` rows.
        """
        list_fn = getattr(self._upgrade_repo, "list_for_server", None)
        if not callable(list_fn):
            return 0
        existing_rows = await list_fn(server_id)
        closed = 0
        now = _utcnow()
        resolved_root = await self._resolve_server_root(server_id, server_root)
        for row in existing_rows:
            row_id = str(getattr(row, "id", ""))
            if exclude_upgrade_id and row_id == exclude_upgrade_id:
                continue
            row_status = str(getattr(row, "status", ""))
            if row_status not in DISCARDABLE_PRE_APPLY_STATUSES:
                continue
            if resolved_root is not None:
                with contextlib.suppress(Exception):
                    await self._discard_disposable_template(server_id, resolved_root, row)
            await self._cleanup_ephemeral_upgrade_branch(server_id, resolved_root, row)
            await self._upgrade_repo.update_status(
                row_id,
                "cancelled",
                pinned_until_confirm=False,
                rolled_back_at=now,
                error_code="OPERATOR_DISCARDED",
                error_message=reason[:512],
            )
            await self._unpin_pre_upgrade_backup(getattr(row, "pre_upgrade_backup_id", None))
            await self._unpin_class_c_snapshot(
                server_id, getattr(row, "class_c_snapshot_id", None)
            )
            await self._unlink_pre_upgrade_lockfile(server_id, row_id)
            await self._cleanup_upgrade_staging_dir(server_id, row_id)
            closed += 1
        return closed

    async def emergency_rollback_upgrade(
        self,
        upgrade_id: str,
        *,
        refresh_service: LiveRefreshService | None = None,
        reason: str = "operator emergency rollback",
        run_health_gate: bool = False,
        on_stage: Callable[[str], Awaitable[None]] | None = None,
        server_root: str | Path | None = None,
    ) -> RollbackResult | None:
        """Roll back the full atomic triad, or discard a pre-apply non-terminal upgrade plan."""
        upgrade = await self._require_upgrade(upgrade_id)
        upgrade_status = str(getattr(upgrade, "status", ""))
        resolved_root = await self._resolve_server_root(str(upgrade.server_id), server_root)
        if upgrade_status in DISCARDABLE_PRE_APPLY_STATUSES:
            discard_reason = (
                reason[:512]
                if reason and "discard" in reason.lower()
                else "operator discarded upgrade plan"
            )
            if resolved_root is not None:
                with contextlib.suppress(Exception):
                    await self._discard_disposable_template(
                        str(upgrade.server_id), resolved_root, upgrade
                    )
            await self._cleanup_ephemeral_upgrade_branch(
                str(upgrade.server_id), resolved_root, upgrade
            )
            await self._upgrade_repo.update_status(
                upgrade_id,
                "cancelled",
                pinned_until_confirm=False,
                rolled_back_at=_utcnow(),
                error_code="OPERATOR_DISCARDED",
                error_message=discard_reason,
            )
            await self._unpin_pre_upgrade_backup(upgrade.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                str(upgrade.server_id), upgrade.class_c_snapshot_id
            )
            await self._unlink_pre_upgrade_lockfile(str(upgrade.server_id), upgrade.id)
            await self._cleanup_upgrade_staging_dir(str(upgrade.server_id), upgrade.id)
            await self.supersede_draft_upgrades(
                str(upgrade.server_id),
                exclude_upgrade_id=upgrade_id,
                reason=discard_reason,
                server_root=resolved_root,
            )
            return None

        if not upgrade.journal_id:
            if upgrade_status not in ("active_pinned", "confirmed", "rolled_back", "cancelled"):
                if resolved_root is not None:
                    with contextlib.suppress(Exception):
                        await self._discard_disposable_template(
                            str(upgrade.server_id), resolved_root, upgrade
                        )
                await self._cleanup_ephemeral_upgrade_branch(
                    str(upgrade.server_id), resolved_root, upgrade
                )
                await self._upgrade_repo.update_status(
                    upgrade_id,
                    "cancelled",
                    pinned_until_confirm=False,
                    rolled_back_at=_utcnow(),
                    error_code="OPERATOR_DISCARDED",
                    error_message=reason[:512],
                )
                await self._unpin_pre_upgrade_backup(upgrade.pre_upgrade_backup_id)
                await self._unpin_class_c_snapshot(
                    str(upgrade.server_id), upgrade.class_c_snapshot_id
                )
                await self._unlink_pre_upgrade_lockfile(str(upgrade.server_id), upgrade.id)
                await self._cleanup_upgrade_staging_dir(str(upgrade.server_id), upgrade.id)
                await self.supersede_draft_upgrades(
                    str(upgrade.server_id),
                    exclude_upgrade_id=upgrade_id,
                    reason="operator discarded upgrade plan",
                    server_root=resolved_root,
                )
                return None
            raise ValidationError("Upgrade has no refresh journal id", field="journal_id")

        if refresh_service is None:
            raise ValidationError(
                "Refresh service is required for journal rollback",
                field="journal_id",
            )

        async def _finalize_rollback() -> None:
            if upgrade.mode == "simple":
                backup_lock_path = self._pre_upgrade_lockfile_backup_path(
                    upgrade.server_id, upgrade.id
                )

                def _restore_lockfile() -> None:
                    if backup_lock_path.is_file() and not backup_lock_path.is_symlink():
                        previous_lockfile = parse_lockfile(backup_lock_path.read_bytes())
                        self._lockfile_service.write(upgrade.server_id, previous_lockfile)

                await asyncio.to_thread(_restore_lockfile)
            await self._upgrade_repo.update_status(
                upgrade_id,
                "rolled_back",
                pinned_until_confirm=False,
                rolled_back_at=_utcnow(),
                error_message=reason[:512],
            )
            await self._unpin_pre_upgrade_backup(upgrade.pre_upgrade_backup_id)
            await self._unpin_class_c_snapshot(
                str(upgrade.server_id),
                upgrade.class_c_snapshot_id,
                refresh_service=refresh_service,
            )
            await self._unlink_pre_upgrade_lockfile(str(upgrade.server_id), upgrade.id)
            await self._cleanup_ephemeral_upgrade_branch(
                str(upgrade.server_id), resolved_root, upgrade
            )
            await self._cleanup_upgrade_staging_dir(str(upgrade.server_id), upgrade.id)

        return await refresh_service.rollback(
            upgrade.server_id,
            upgrade.journal_id,
            reason=reason,
            run_health_gate=run_health_gate,
            on_stage=on_stage,
            on_restored=_finalize_rollback,
        )


__all__ = [
    "ModpackUpgradeService",
    "SQLServerUpgradeRepository",
    "SimpleStagingExporter",
]
