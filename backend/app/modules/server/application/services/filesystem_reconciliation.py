import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from app.core.config import AppSettings
from app.core.identity import IDENTITY
from app.modules.server.application.lifecycle_lock import (
    ServerLifecycleLeaseManager,
    ServerLifecycleLockTimeoutError,
)
from app.modules.server.application.services.identity_writer import write_server_identity
from app.modules.server.application.services.import_service import scan_server_directory
from app.modules.server.application.supervisor import RuntimeSupervisor
from app.modules.server.domain.aggregate import Server, ServerStatus
from app.modules.server.domain.repository import ServerRepository
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LaunchConfiguration,
    LocationType,
    MemoryAllocation,
    PortNumber,
    RuntimeInfo,
    ServerDeployment,
    ServerProperties,
    ServerType,
    build_server_handle,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.fs import FileSystem, local_fs
from app.modules.server.infrastructure.providers import (
    provider_factory as default_provider_factory,
)
from app.modules.server.infrastructure.providers.base import (
    ProviderFactory,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.reconciliation.fs")

DESTROY_TIMEOUT_SECONDS: float = 10.0

# ---------------------------------------------------------------------------
# Reconciliation Result
# ---------------------------------------------------------------------------


@dataclass
class ReconciliationResult:
    imported: list[dict] = field(default_factory=list)
    updated: list[dict] = field(default_factory=list)
    deleted: list[dict] = field(default_factory=list)
    missing: list[dict] = field(default_factory=list)
    broken: list[dict] = field(default_factory=list)
    unchanged: list[dict] = field(default_factory=list)
    ignored: list[dict] = field(default_factory=list)
    invalid_identity: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    identity_written: list[dict] = field(default_factory=list)
    identity_healed: list[dict] = field(default_factory=list)
    total_dirs_found: int = 0
    total_minecraft_dirs: int = 0
    started_at: str = ""
    finished_at: str = ""
    duration_ms: float = 0.0

    @property
    def total_imported(self) -> int:
        return len(self.imported)

    @property
    def total_updated(self) -> int:
        return len(self.updated)

    @property
    def total_deleted(self) -> int:
        return len(self.deleted)

    @property
    def total_missing(self) -> int:
        return len(self.missing)

    @property
    def total_broken(self) -> int:
        return len(self.broken)

    @property
    def total_unchanged(self) -> int:
        return len(self.unchanged)

    @property
    def total_ignored(self) -> int:
        return len(self.ignored)

    @property
    def total_invalid_identity(self) -> int:
        return len(self.invalid_identity)

    @property
    def total_errors(self) -> int:
        return len(self.errors)

    @property
    def total_healed(self) -> int:
        return len(self.identity_healed)


# ===================================================================
# Stage 1 — Filesystem Scanner
# ===================================================================


@dataclass
class FsEntry:
    path: str
    name: str


# ===================================================================
# Stage 2 — Identity Reader
# ===================================================================


class IdentityStatus(Enum):
    VALID = "valid"
    INVALID = "invalid"
    MISSING = "missing"


@dataclass
class IdentityResult:
    status: IdentityStatus
    uid: str = ""
    identity: dict | None = None
    error: str | None = None


# ===================================================================
# Stage 3 — Minecraft Detector
# ===================================================================


class ScanCategory(Enum):
    MINECRAFT_VALID = "valid"
    MINECRAFT_BROKEN = "broken"
    NOT_MINECRAFT = "not_minecraft"
    SCAN_FAILED = "scan_failed"


@dataclass
class ScanOutcome:
    scanned: dict | None
    category: ScanCategory
    is_minecraft: bool
    is_broken: bool
    broken_reasons: list[str]
    scan_error: str | None = None


# ===================================================================
# Stage 4 — Plan
# ===================================================================


class ActionType(Enum):
    IMPORT = "import"
    UPDATE_BROKEN = "update_broken"
    UPDATE_REPAIRED = "update_repaired"
    UPDATE_DEPLOYMENT = "update_deployment"
    MARK_MISSING = "mark_missing"
    DELETE = "delete"
    UNCHANGED = "unchanged"
    IGNORE = "ignore"
    INVALID_IDENTITY = "invalid_identity"
    REPAIR_IDENTITY = "repair_identity"
    HEAL_IDENTITY = "heal_identity"


@dataclass
class PlanAction:
    action: ActionType
    fs_entry: FsEntry | None = None
    identity: IdentityResult | None = None
    scan: ScanOutcome | None = None
    db_server: Server | None = None


@dataclass
class ReconciliationPlan:
    actions: list[PlanAction] = field(default_factory=list)


# ===================================================================
# Filesystem Reconciliation Service
# ===================================================================


class FilesystemReconciliationService:
    def __init__(
        self,
        repo: ServerRepository,
        fs: FileSystem | None = None,
        provider_factory: ProviderFactory | None = None,
    ) -> None:
        self._repo = repo
        self._fs = fs or local_fs
        self._provider_factory = provider_factory or default_provider_factory
        self._last_plan: ReconciliationPlan | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def reconcile(
        self,
        dry_run: bool = False,
    ) -> ReconciliationResult:
        started_at = datetime.now(UTC)
        start_ms = time.monotonic()
        entries = self._scan_filesystem(await self._active_refresh_names())
        if not entries:
            logger.info("data/servers/ does not exist or is empty — nothing to reconcile")
            return ReconciliationResult()

        identities = self._read_identities(entries)
        scans = self._detect_minecraft(entries)
        db_servers = await self._repo.list()
        self._last_plan = self._build_plan(entries, identities, scans, db_servers)

        total_mc = sum(1 for s in scans if s.is_minecraft)
        total_dirs = len(entries)

        if dry_run:
            result = self._plan_to_result(self._last_plan)
            result.total_dirs_found = total_dirs
            result.total_minecraft_dirs = total_mc
            result.started_at = started_at.isoformat()
            result.finished_at = datetime.now(UTC).isoformat()
            result.duration_ms = (time.monotonic() - start_ms) * 1000
            return result

        result = await self._execute_plan(self._last_plan)
        result.total_dirs_found = total_dirs
        result.total_minecraft_dirs = total_mc
        finished_at = datetime.now(UTC)
        result.started_at = started_at.isoformat()
        result.finished_at = finished_at.isoformat()
        result.duration_ms = (time.monotonic() - start_ms) * 1000
        self._log_summary(result)
        return result

    # ------------------------------------------------------------------
    # Stage 1 — Scan filesystem directories
    # ------------------------------------------------------------------

    async def _active_refresh_names(self) -> set[str]:
        """Directory names referenced by non-terminal refresh journals.

        A live refresh owns its staging/previous trees while its journal is
        active; treating them as servers would let reconciliation delete or
        import a tree mid-swap. Failures here are non-fatal: the suffix filter
        below still excludes the standard swap tree names.
        """
        try:
            from app.core.host_state import resolve_host_state_layout
            from app.modules.versioning.infrastructure.refresh_journal import (
                RefreshJournalRepository,
            )

            repository = RefreshJournalRepository(resolve_host_state_layout())
            try:
                records = await repository.list_incomplete()
            finally:
                repository.close()
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("Unable to read active refresh journals: %s", exc)
            return set()
        names: set[str] = set()
        for record in records:
            for raw in (record.staging_path, record.previous_path):
                if raw:
                    names.add(Path(raw).name)
            for suffix in (
                ".rollback",
                ".rollback-prev",
                ".staging",
                ".prev",
            ):
                names.add(f"{record.server_id}{suffix}")
        return names

    def _scan_filesystem(self, excluded_names: set[str] | None = None) -> list[FsEntry]:
        excluded = excluded_names or set()
        data_dir = AppSettings().servers_data_dir
        data_path = Path(os.path.abspath(data_dir))
        if not data_path.is_dir():
            return []
        entries: list[FsEntry] = []
        for entry in sorted(data_path.iterdir()):
            name = entry.name
            if (
                name.endswith(".staging")
                or name.endswith(".prev")
                or name.endswith(".rollback")
                or name.endswith(".rollback-prev")
                or name.startswith(".onx-")
                or name in excluded
            ):
                continue
            if entry.is_dir():
                entries.append(FsEntry(path=str(entry), name=name))
        return entries

    # ------------------------------------------------------------------
    # Stage 2 — Read (or generate) identity for every directory
    # ------------------------------------------------------------------

    def _read_identities(self, entries: list[FsEntry]) -> list[IdentityResult]:
        return [self._read_single_identity(e) for e in entries]

    def _identity_paths(self, dir_path: str) -> list[str]:
        """Return candidate identity file paths in priority order: NEW first, then LEGACY."""
        base = Path(dir_path)
        return [
            str(base / IDENTITY.identity_dir_new / IDENTITY.identity_file),  # NEW primary
            str(base / IDENTITY.identity_dir_legacy / IDENTITY.identity_file),  # LEGACY fallback
        ]

    def _read_single_identity(self, entry: FsEntry) -> IdentityResult:
        """Try NEW location first, then LEGACY. Accept both manager values.
        If LEGACY is read successfully, trigger migration write to NEW location.
        """
        for path in self._identity_paths(entry.path):
            if not self._fs.exists(path):
                continue
            try:
                raw = json.loads(self._fs.read_text(path))
            except (json.JSONDecodeError, OSError) as exc:
                # Corrupted file — try next location instead of failing fast
                logger.warning(
                    "Failed to read identity at %s: %s; trying fallback",
                    path,
                    exc,
                )
                continue

            if not isinstance(raw, dict):
                continue  # try next location

            version = raw.get("version", 0)
            if version != IDENTITY.identity_version:
                continue  # try next location

            uid = raw.get("uid") or raw.get("server_id")
            if not isinstance(uid, str) or len(uid) != 32:
                continue  # try next location

            # ACCEPT both manager values (field was never validated before)
            manager = raw.get("manager", "")
            if manager not in (
                IDENTITY.manager_field_legacy,
                IDENTITY.manager_field_new,
            ):
                logger.debug(
                    "Identity manager field %r not in expected set; accepting anyway",
                    manager,
                )

            # MIGRATION-ON-READ: if we read from legacy path, write new identity atomically
            legacy_path = str(
                Path(entry.path) / IDENTITY.identity_dir_legacy / IDENTITY.identity_file
            )
            if path == legacy_path:
                try:
                    provider = raw.get("provider", "local")
                    self._write_single_identity_atomic(
                        entry.path, uid, location="new", provider=provider
                    )
                    logger.info(
                        "Migrated identity for %s from legacy to new location",
                        uid,
                    )
                except Exception as exc:
                    logger.warning("Failed to migrate identity for %s: %s", uid, exc)

            return IdentityResult(status=IdentityStatus.VALID, uid=uid, identity=raw)

        return IdentityResult(status=IdentityStatus.MISSING)

    # ------------------------------------------------------------------
    # Stage 3 — Detect whether each directory is a Minecraft server
    # ------------------------------------------------------------------

    def _detect_minecraft(self, entries: list[FsEntry]) -> list[ScanOutcome]:
        return [self._detect_single(e) for e in entries]

    def _detect_single(self, entry: FsEntry) -> ScanOutcome:
        try:
            scanned = scan_server_directory(entry.path, fs=self._fs)
        except (NotADirectoryError, ValueError) as exc:
            return ScanOutcome(
                scanned=None,
                category=ScanCategory.SCAN_FAILED,
                is_minecraft=False,
                is_broken=True,
                broken_reasons=[str(exc)],
                scan_error=str(exc),
            )
        except Exception as exc:
            logger.warning("Unexpected scan error %s: %s", entry.path, exc)
            return ScanOutcome(
                scanned=None,
                category=ScanCategory.SCAN_FAILED,
                is_minecraft=False,
                is_broken=True,
                broken_reasons=[f"Scan error: {exc}"],
                scan_error=str(exc),
            )

        reasons: list[str] = []
        has_argfile = any(
            Path(entry.path).glob(pattern)
            for pattern in (
                "libraries/net/neoforged/neoforge/*/unix_args.txt",
                "libraries/net/neoforged/neoforge/*/win_args.txt",
                "libraries/net/minecraftforge/forge/*/unix_args.txt",
                "libraries/net/minecraftforge/forge/*/win_args.txt",
                "libraries/org/quiltmc/quilt-loader/*/unix_args.txt",
            )
        )
        has_executable = bool(
            scanned.get("server_jar")
            or scanned.get("run_script")
            or has_argfile
            or self._fs.exists(str(Path(entry.path) / "run.sh"))
            or self._fs.exists(str(Path(entry.path) / "run.bat"))
        )
        if not has_executable:
            reasons.append("No server jar or run script detected")
        if not scanned.get("properties"):
            reasons.append("No server.properties found or empty")

        if reasons:
            return ScanOutcome(
                scanned=scanned,
                category=ScanCategory.MINECRAFT_BROKEN,
                is_minecraft=True,
                is_broken=True,
                broken_reasons=reasons,
            )

        return ScanOutcome(
            scanned=scanned,
            category=ScanCategory.MINECRAFT_VALID,
            is_minecraft=True,
            is_broken=False,
            broken_reasons=[],
        )

    # ------------------------------------------------------------------
    # Stage 4 — Build reconciliation plan (no writes)
    # ------------------------------------------------------------------

    def _build_plan(
        self,
        entries: list[FsEntry],
        identities: list[IdentityResult],
        scans: list[ScanOutcome],
        db_servers: list[Server],
    ) -> ReconciliationPlan:
        plan = ReconciliationPlan()
        db_by_id: dict[str, Server] = {str(s.id): s for s in db_servers}
        db_by_path: dict[str, list[Server]] = {}
        for s in db_servers:
            if s.deployment and s.deployment.root_path:
                try:
                    norm = str(Path(s.deployment.root_path).resolve())
                    db_by_path.setdefault(norm, []).append(s)
                except (ValueError, OSError):
                    pass

        accounted: set[str] = set()
        claimed_paths: set[str] = set()
        data_dir = self._servers_data_dir()

        def _account_server(server_id: str, entry_path: str | None = None) -> None:
            accounted.add(server_id)
            if entry_path:
                with contextlib.suppress(ValueError, OSError):
                    claimed_paths.add(str(Path(entry_path).resolve()))
            s = db_by_id.get(server_id)
            if s and s.deployment and s.deployment.root_path:
                with contextlib.suppress(ValueError, OSError):
                    claimed_paths.add(str(Path(s.deployment.root_path).resolve()))

        def _score_candidate(s: Server) -> tuple[int, datetime]:
            score = 0
            if s.missing_since is None:
                score += 100
            if s.status in (ServerStatus.RUNNING, ServerStatus.STARTING, ServerStatus.CREATED):
                score += 50
            if s.runtime and s.runtime.provider == "docker":
                score += 25
            up_time = s.updated_at or s.created_at or datetime.min.replace(tzinfo=UTC)
            return (score, up_time)

        for i, entry in enumerate(entries):
            identity = identities[i]
            scan = scans[i]

            if scan.category == ScanCategory.SCAN_FAILED:
                matched_server: Server | None = None
                if identity.uid and identity.uid in db_by_id:
                    matched_server = db_by_id[identity.uid]
                    _account_server(identity.uid, entry.path)

                try:
                    norm_entry = str(Path(entry.path).resolve())
                    for s in db_by_path.get(norm_entry, []):
                        _account_server(str(s.id), entry.path)
                        if matched_server is None:
                            matched_server = s
                except (ValueError, OSError):
                    pass

                plan.actions.append(
                    PlanAction(
                        action=ActionType.IGNORE,
                        fs_entry=entry,
                        identity=identity,
                        scan=scan,
                        db_server=matched_server,
                    )
                )
                continue

            if identity.status == IdentityStatus.VALID:
                uid = identity.uid
                if uid in db_by_id:
                    server = db_by_id[uid]
                    _account_server(uid, entry.path)
                    self._classify_existing(server, entry, scan, plan)
                else:
                    plan.actions.append(
                        PlanAction(
                            action=ActionType.IMPORT,
                            fs_entry=entry,
                            identity=identity,
                            scan=scan,
                        )
                    )

            elif identity.status == IdentityStatus.MISSING:
                if scan.is_minecraft:
                    norm_entry = str(Path(entry.path).resolve())
                    matching = [
                        s for s in db_by_path.get(norm_entry, [])
                        if str(s.id) not in accounted
                    ]
                    if matching:
                        primary = sorted(matching, key=_score_candidate, reverse=True)[0]
                        _account_server(str(primary.id), entry.path)
                        if len(matching) > 1:
                            logger.warning(
                                "Duplicate DB servers match root_path %s: adopted %s (%s), "
                                "others will be marked stale",
                                entry.path,
                                primary.name,
                                primary.id,
                            )
                        plan.actions.append(
                            PlanAction(
                                action=ActionType.HEAL_IDENTITY,
                                fs_entry=entry,
                                scan=scan,
                                db_server=primary,
                                identity=IdentityResult(
                                    status=IdentityStatus.MISSING, uid=str(primary.id)
                                ),
                            )
                        )
                    else:
                        uid = uuid.uuid4().hex
                        plan.actions.append(
                            PlanAction(
                                action=ActionType.IMPORT,
                                fs_entry=entry,
                                identity=IdentityResult(status=IdentityStatus.MISSING, uid=uid),
                                scan=scan,
                            )
                        )
                else:
                    plan.actions.append(
                        PlanAction(
                            action=ActionType.IGNORE,
                            fs_entry=entry,
                            identity=IdentityResult(
                                status=IdentityStatus.MISSING, uid=uuid.uuid4().hex
                            ),
                            scan=scan,
                        )
                    )

            elif identity.status == IdentityStatus.INVALID:
                norm_entry = str(Path(entry.path).resolve())
                matching = [
                    s for s in db_by_path.get(norm_entry, [])
                    if str(s.id) not in accounted
                ]
                if matching and scan.is_minecraft:
                    primary = sorted(matching, key=_score_candidate, reverse=True)[0]
                    _account_server(str(primary.id), entry.path)
                    plan.actions.append(
                        PlanAction(
                            action=ActionType.HEAL_IDENTITY,
                            fs_entry=entry,
                            scan=scan,
                            db_server=primary,
                            identity=IdentityResult(
                                status=IdentityStatus.INVALID, uid=str(primary.id)
                            ),
                        )
                    )
                else:
                    plan.actions.append(
                        PlanAction(
                            action=ActionType.REPAIR_IDENTITY,
                            fs_entry=entry,
                            identity=identity,
                            scan=scan,
                        )
                    )

        for sid, server in db_by_id.items():
            if sid in accounted:
                continue
            if self._is_outside_data_dir(server, data_dir):
                continue
            if server.deployment and server.deployment.root_path:
                try:
                    norm_path = str(Path(server.deployment.root_path).resolve())
                    if (
                        norm_path not in claimed_paths
                        and (Path(norm_path).is_dir() or self._fs.is_dir(norm_path))
                    ):
                        continue
                except (ValueError, OSError):
                    pass
            if server.missing_since is not None:
                plan.actions.append(
                    PlanAction(
                        action=ActionType.DELETE,
                        db_server=server,
                    )
                )
            else:
                plan.actions.append(
                    PlanAction(
                        action=ActionType.MARK_MISSING,
                        db_server=server,
                    )
                )

        return plan

    def _classify_existing(
        self,
        server: Server,
        entry: FsEntry,
        scan: ScanOutcome,
        plan: ReconciliationPlan,
    ) -> None:
        if server.status == ServerStatus.PROVISIONING:
            plan.actions.append(
                PlanAction(
                    action=ActionType.UNCHANGED,
                    db_server=server,
                )
            )
            return

        if scan.is_broken and server.status != ServerStatus.BROKEN:
            plan.actions.append(
                PlanAction(
                    action=ActionType.UPDATE_BROKEN,
                    fs_entry=entry,
                    scan=scan,
                    db_server=server,
                )
            )
        elif not scan.is_broken and server.status == ServerStatus.BROKEN:
            plan.actions.append(
                PlanAction(
                    action=ActionType.UPDATE_REPAIRED,
                    fs_entry=entry,
                    scan=scan,
                    db_server=server,
                )
            )
        elif self._deployment_needs_update(server, entry, scan):
            plan.actions.append(
                PlanAction(
                    action=ActionType.UPDATE_DEPLOYMENT,
                    fs_entry=entry,
                    scan=scan,
                    db_server=server,
                )
            )
        else:
            plan.actions.append(
                PlanAction(
                    action=ActionType.UNCHANGED,
                    db_server=server,
                )
            )

    @staticmethod
    def _deployment_differs(
        deployment: ServerDeployment, entry: FsEntry, current_jar: str
    ) -> bool:
        if not deployment.root_path or not os.path.isabs(deployment.root_path):
            return True
        if os.path.abspath(deployment.root_path) != os.path.abspath(entry.path):
            return True
        return deployment.startup_jar != current_jar

    def _deployment_needs_update(self, server: Server, entry: FsEntry, scan: ScanOutcome) -> bool:
        if not server.deployment:
            return True
        scanned = scan.scanned or {}
        current_jar = scanned.get("server_jar") or "server.jar"
        return self._deployment_differs(server.deployment, entry, current_jar)

    def _is_outside_data_dir(self, server: Server, data_dir: str) -> bool:
        dep = server.deployment
        if dep is None or not dep.root_path:
            return True
        try:
            root = Path(dep.root_path).resolve()
            dd = Path(data_dir).resolve()
            return not root.is_relative_to(dd)
        except (ValueError, OSError):
            return True

    def _servers_data_dir(self) -> str:
        return AppSettings().servers_data_dir

    # ------------------------------------------------------------------
    # Stage 5 — Execute plan (writes to DB)
    # ------------------------------------------------------------------

    async def _execute_plan(self, plan: ReconciliationPlan) -> ReconciliationResult:
        result = ReconciliationResult()
        for pa in plan.actions:
            try:
                handler = self._handler_for(pa.action)
                await handler(pa, result)
            except Exception as exc:
                logger.exception("Action failed: %s on %s", pa.action.value, self._action_path(pa))
                result.errors.append(
                    {
                        "path": self._action_path(pa),
                        "action": pa.action.value,
                        "error": str(exc),
                    }
                )
        return result

    def _handler_for(self, action: ActionType):
        handlers = {
            ActionType.IMPORT: self._handle_import,
            ActionType.UPDATE_BROKEN: self._handle_update_broken,
            ActionType.UPDATE_REPAIRED: self._handle_update_repaired,
            ActionType.UPDATE_DEPLOYMENT: self._handle_update_deployment,
            ActionType.MARK_MISSING: self._handle_mark_missing,
            ActionType.DELETE: self._handle_delete,
            ActionType.UNCHANGED: self._handle_unchanged,
            ActionType.IGNORE: self._handle_ignore,
            ActionType.INVALID_IDENTITY: self._handle_invalid_identity,
            ActionType.REPAIR_IDENTITY: self._handle_repair_identity,
            ActionType.HEAL_IDENTITY: self._handle_heal_identity,
        }
        return handlers[action]

    def _action_path(self, pa: PlanAction) -> str:
        if pa.fs_entry:
            return pa.fs_entry.path
        if pa.db_server:
            return str(pa.db_server.id)
        return "unknown"

    async def _handle_heal_identity(
        self, pa: PlanAction, result: ReconciliationResult
    ) -> None:
        server = pa.db_server
        entry = pa.fs_entry
        scan = pa.scan
        sid = str(server.id)
        provider = (
            server.runtime.provider
            if server.runtime and server.runtime.provider
            else default_provider_for_platform()
        )

        self._write_single_identity(entry.path, sid, result, provider=provider)

        updated = False
        if server.missing_since is not None:
            server._missing_since = None
            server._updated_at = datetime.now(UTC)
            updated = True

        if scan.is_broken and server.status != ServerStatus.BROKEN:
            server.mark_broken()
            result.broken.append(
                {
                    "server_id": sid,
                    "name": server.name,
                    "path": entry.path,
                    "reasons": scan.broken_reasons,
                }
            )
            updated = True
        elif not scan.is_broken and server.status == ServerStatus.BROKEN:
            server.mark_repaired()
            result.updated.append(
                {
                    "server_id": sid,
                    "name": server.name,
                    "path": entry.path,
                }
            )
            updated = True

        if server.deployment:
            current_jar = (scan.scanned or {}).get("server_jar") or "server.jar"
            if self._deployment_differs(server.deployment, entry, current_jar):
                server.update_deployment(
                    self._build_deployment(entry, scan, existing_deployment=server.deployment)
                )
                updated = True

        if updated:
            await self._repo.save(server)

        result.identity_healed.append(
            {
                "server_id": sid,
                "name": server.name,
                "path": entry.path,
                "provider": provider,
            }
        )
        logger.info(
            "Healed on-disk identity for server %s (%s) with provider %s",
            server.name,
            sid,
            provider,
        )

    async def _handle_import(self, pa: PlanAction, result: ReconciliationResult) -> None:
        uid = pa.identity.uid
        entry = pa.fs_entry
        scan = pa.scan

        provider = (
            (pa.identity.identity or {}).get("provider")
            if pa.identity and pa.identity.identity
            else default_provider_for_platform()
        )

        self._write_single_identity(entry.path, uid, result, provider=provider)

        server = self._build_server_from_scan(ServerId(uid), entry, scan, provider=provider)

        if scan.is_broken:
            server.mark_broken()
            result.broken.append(
                {
                    "server_id": uid,
                    "name": server.name,
                    "path": entry.path,
                    "reasons": scan.broken_reasons,
                }
            )

        await self._repo.save(server)
        result.imported.append(
            {
                "server_id": uid,
                "name": server.name,
                "path": entry.path,
                "broken": scan.is_broken,
            }
        )
        logger.info("Imported server %s (%s) from %s", server.name, uid, entry.path)

    async def _handle_update_broken(self, pa: PlanAction, result: ReconciliationResult) -> None:
        server = pa.db_server
        entry = pa.fs_entry
        scan = pa.scan

        if server.deployment:
            current_jar = (scan.scanned or {}).get("server_jar") or "server.jar"
            if self._deployment_differs(server.deployment, entry, current_jar):
                server.update_deployment(
                    self._build_deployment(entry, scan, existing_deployment=server.deployment)
                )
        server.mark_broken()

        await self._repo.save(server)
        result.broken.append(
            {
                "server_id": str(server.id),
                "name": server.name,
                "path": entry.path,
                "reasons": scan.broken_reasons,
            }
        )
        result.updated.append(
            {
                "server_id": str(server.id),
                "name": server.name,
                "path": entry.path,
            }
        )
        logger.info("Marked server %s (%s) as BROKEN", server.name, server.id)

    async def _handle_update_repaired(self, pa: PlanAction, result: ReconciliationResult) -> None:
        server = pa.db_server
        entry = pa.fs_entry
        scan = pa.scan

        if server.deployment:
            current_jar = (scan.scanned or {}).get("server_jar") or "server.jar"
            if self._deployment_differs(server.deployment, entry, current_jar):
                server.update_deployment(
                    self._build_deployment(entry, scan, existing_deployment=server.deployment)
                )
        server.mark_repaired()

        await self._repo.save(server)
        result.updated.append(
            {
                "server_id": str(server.id),
                "name": server.name,
                "path": entry.path,
            }
        )
        logger.info("Server %s (%s) repaired — restored to CREATED", server.name, server.id)

    async def _handle_update_deployment(self, pa: PlanAction, result: ReconciliationResult) -> None:
        server = pa.db_server
        entry = pa.fs_entry
        scan = pa.scan

        server.update_deployment(
            self._build_deployment(entry, scan, existing_deployment=server.deployment)
        )
        await self._repo.save(server)
        result.updated.append(
            {
                "server_id": str(server.id),
                "name": server.name,
                "path": entry.path,
            }
        )
        logger.info("Updated deployment for %s (%s)", server.name, server.id)

    async def _handle_mark_missing(self, pa: PlanAction, result: ReconciliationResult) -> None:
        server = pa.db_server
        sid = str(server.id)
        server.mark_missing()
        await self._repo.save(server)
        result.missing.append(
            {
                "server_id": sid,
                "name": server.name,
            }
        )
        logger.warning("Marked server %s (%s) as missing — directory not found", server.name, sid)

    async def _handle_delete(self, pa: PlanAction, result: ReconciliationResult) -> None:
        from sqlalchemy.ext.asyncio import AsyncSession

        server = pa.db_server
        sid = str(server.id)
        session = getattr(self._repo, "_session", None)
        if isinstance(session, AsyncSession) and session.in_transaction():
            # Flush/commit earlier plan actions before acquiring the independent
            # lifecycle lease so SQLite does not self-deadlock on BEGIN IMMEDIATE.
            await session.commit()

        lease_mgr = ServerLifecycleLeaseManager()
        try:
            async with lease_mgr.acquire(sid, holder="FilesystemReconciliation", wait_timeout=0.0):
                # Re-check at execution time that the directory is absent
                if server.deployment and server.deployment.root_path:
                    try:
                        root_path = Path(server.deployment.root_path).resolve()
                        if root_path.is_dir() or self._fs.is_dir(str(root_path)):
                            logger.warning(
                                "Aborting DELETE for server %s (%s): directory %s still exists",
                                server.name,
                                sid,
                                server.deployment.root_path,
                            )
                            return
                    except (ValueError, OSError):
                        pass

                # Teardown provider resources (containers, tmux sessions, etc.) before DB purge
                provider_type = (
                    server.runtime.provider
                    if server.runtime and server.runtime.provider
                    else default_provider_for_platform()
                )
                root_path = server.deployment.root_path if server.deployment else None
                handle = build_server_handle(server, provider_type, server_dir=root_path)
                if root_path and "root_path" not in handle.metadata:
                    handle.metadata["root_path"] = root_path

                with contextlib.suppress(Exception):
                    await RuntimeSupervisor.stop_for(sid)
                try:
                    provider = self._provider_factory.get(provider_type)
                    await asyncio.wait_for(
                        provider.destroy(handle),
                        timeout=DESTROY_TIMEOUT_SECONDS,
                    )
                    logger.info(
                        "Destroyed provider resources for deleted server %s (%s)",
                        server.name,
                        sid,
                    )
                except Exception as e:
                    logger.warning(
                        "Failed to destroy provider resources for deleted server %s: %s",
                        sid,
                        e,
                    )

                # Remove remote exposure routes before any exposure rows are
                # deleted, so vanishing servers cannot leak provider tunnels.
                # Failures are logged and swallowed: local deletion proceeds
                # and the orphan sweep retries the remote cleanup.
                try:
                    from app.modules.exposure.application.commands import (
                        teardown_server_routes,
                    )

                    await teardown_server_routes(sid)
                except Exception as exc:
                    logger.warning(
                        "Exposure teardown for vanished server %s incomplete (continuing): %s",
                        sid,
                        exc,
                    )

                if isinstance(session, AsyncSession):
                    from app.modules.server.application.commands.delete_server import (
                        _cleanup_server_scoped_records,
                    )
                    from app.tasks.scheduler import get_scheduler

                    try:
                        retired = await _cleanup_server_scoped_records(session, sid)
                        server.mark_deleted()
                        await self._repo.delete(server.id)
                        # Release SQLite's writer slot before the independent lease release.
                        await session.commit()
                    except Exception:
                        await session.rollback()
                        logger.exception("Failed to clean up vanished server %s", sid)
                        raise
                    if retired and (scheduler := get_scheduler()) is not None:
                        scheduler.forget_jobs(retired)
                else:
                    server.mark_deleted()
                    await self._repo.delete(server.id)
                result.deleted.append(
                    {
                        "server_id": sid,
                        "name": server.name,
                    }
                )
                logger.info("Deleted MISSING server %s (%s) — second pass", server.name, sid)
        except ServerLifecycleLockTimeoutError:
            logger.info(
                "Server %s is locked by an active operation; skipping reconciliation delete",
                sid,
            )
            return

    async def _handle_unchanged(self, pa: PlanAction, result: ReconciliationResult) -> None:
        result.unchanged.append(
            {
                "server_id": str(pa.db_server.id),
                "name": pa.db_server.name,
            }
        )

    async def _handle_ignore(self, pa: PlanAction, result: ReconciliationResult) -> None:
        if (
            pa.identity
            and pa.identity.uid
            and (not pa.scan or pa.scan.category != ScanCategory.SCAN_FAILED)
        ):
            self._write_single_identity(pa.fs_entry.path, pa.identity.uid, result)
        reason = (
            "Scan failed"
            if pa.scan and pa.scan.category == ScanCategory.SCAN_FAILED
            else "Not a Minecraft server"
        )
        result.ignored.append(
            {
                "path": pa.fs_entry.path,
                "reason": reason,
            }
        )
        logger.debug("Ignored directory %s (%s)", pa.fs_entry.path, reason)

    async def _handle_invalid_identity(self, pa: PlanAction, result: ReconciliationResult) -> None:
        result.invalid_identity.append(
            {
                "path": pa.fs_entry.path,
                "error": pa.identity.error or "Invalid identity file",
                "identity": pa.identity.identity,
            }
        )
        logger.warning("Invalid identity in %s: %s", pa.fs_entry.path, pa.identity.error)

    async def _handle_repair_identity(self, pa: PlanAction, result: ReconciliationResult) -> None:
        new_uid = uuid.uuid4().hex
        self._write_single_identity(pa.fs_entry.path, new_uid, result)
        logger.info("Repaired identity in %s → new UID: %s", pa.fs_entry.path, new_uid)

        new_scan = self._detect_single(pa.fs_entry)
        if new_scan.category == ScanCategory.SCAN_FAILED:
            result.ignored.append(
                {
                    "path": pa.fs_entry.path,
                    "reason": f"Identity repaired but scan failed: {new_scan.scan_error}",
                }
            )
            return

        if not new_scan.is_minecraft:
            result.ignored.append(
                {
                    "path": pa.fs_entry.path,
                    "reason": "Identity repaired but directory is not a Minecraft server",
                }
            )
            return

        server = self._build_server_from_scan(ServerId(new_uid), pa.fs_entry, new_scan)

        if new_scan.is_broken:
            server.mark_broken()
            result.broken.append(
                {
                    "server_id": new_uid,
                    "name": server.name,
                    "path": pa.fs_entry.path,
                    "reasons": new_scan.broken_reasons,
                }
            )

        await self._repo.save(server)
        result.imported.append(
            {
                "server_id": new_uid,
                "name": server.name,
                "path": pa.fs_entry.path,
                "broken": new_scan.is_broken,
                "repaired_identity": True,
            }
        )
        logger.info("Imported server after identity repair: %s (%s)", server.name, new_uid)

    # ------------------------------------------------------------------
    # Build helpers (reuse scan_server_directory output)
    # ------------------------------------------------------------------

    def _build_server_properties(self, scanned: dict | None) -> ServerProperties:
        props = (scanned or {}).get("properties", {})
        return ServerProperties(
            port=PortNumber(props.get("port", 25565)),
            motd=props.get("motd", "A Minecraft Server"),
            max_players=props.get("max_players", 20),
            gamemode=props.get("gamemode", "survival"),
            difficulty=props.get("difficulty", "easy"),
            spawn_protection=props.get("spawn_protection", 16),
            pvp=props.get("pvp", True),
            enable_command_block=props.get("enable_command_block", False),
            online_mode=props.get("online_mode", True),
            whitelist=props.get("whitelist", False),
            view_distance=props.get("view_distance", 10),
            simulation_distance=props.get("simulation_distance", 10),
        )

    def _build_deployment(
        self,
        entry: FsEntry,
        scan: ScanOutcome,
        *,
        existing_deployment: ServerDeployment | None = None,
        location_type: LocationType | None = None,
    ) -> ServerDeployment:
        jar = (scan.scanned or {}).get("server_jar") or "server.jar"
        run_script = (scan.scanned or {}).get("run_script")
        has_run = bool(
            run_script
            or self._fs.exists(str(Path(entry.path) / "run.sh"))
            or self._fs.exists(str(Path(entry.path) / "run.bat"))
        )
        startup_cmd = (
            f"bash {run_script or 'run.sh'} nogui"
            if (has_run or jar.endswith((".sh", ".bat")))
            else ""
        )
        resolved_location_type = location_type or (
            existing_deployment.location_type if existing_deployment else LocationType.LOCAL
        )
        resolved_location_uri = (
            existing_deployment.location_uri if existing_deployment else ""
        )
        return ServerDeployment(
            location_type=resolved_location_type,
            location_uri=resolved_location_uri,
            root_path=os.path.abspath(entry.path),
            working_directory=".",
            startup_jar=jar,
            startup_command=startup_cmd,
        )

    def _find_name(self, entry: FsEntry, scan: ScanOutcome) -> str:
        return (scan.scanned or {}).get("name") or entry.name

    # ------------------------------------------------------------------
    # Shared Builder — constructs a Server domain object from scan data.
    # Centralizes property/deployment construction so ImportService
    # scan output is used directly without duplicating the mapping.
    # ------------------------------------------------------------------

    def _build_server_from_scan(
        self,
        server_id: ServerId,
        entry: FsEntry,
        scan: ScanOutcome,
        provider: str | None = None,
    ) -> Server:
        name = self._find_name(entry, scan)
        scanned_type = (scan.scanned or {}).get("server_type", "vanilla")
        try:
            server_type = ServerType(scanned_type)
        except ValueError:
            server_type = ServerType.VANILLA

        mc_version_str = (scan.scanned or {}).get("minecraft_version", "")
        mc_version = (
            MinecraftVersion.parse(mc_version_str) if mc_version_str else MinecraftVersion(0, 0)
        )

        runtime_provider = provider or default_provider_for_platform()
        props = self._build_server_properties(scan.scanned)
        deployment = self._build_deployment(
            entry,
            scan,
            location_type=(
                LocationType.DOCKER if runtime_provider == "docker" else LocationType.LOCAL
            ),
        )

        launch_config = None
        run_script = (scan.scanned or {}).get("run_script")
        server_jar = (scan.scanned or {}).get("server_jar") or ""
        has_run = bool(
            run_script
            or self._fs.exists(str(Path(entry.path) / "run.sh"))
            or self._fs.exists(str(Path(entry.path) / "run.bat"))
        )
        if (
            has_run
            or server_jar.endswith((".sh", ".bat"))
            or server_type in (ServerType.FORGE, ServerType.NEOFORGE)
        ):
            script_cmd = ["bash", run_script or "run.sh", "nogui"]
            launch_config = LaunchConfiguration(startup_command=script_cmd)

        return Server(
            server_id=server_id,
            name=name,
            server_type=server_type,
            minecraft_version=mc_version,
            memory=MemoryAllocation(min_mb=1024, max_mb=2048),
            java_args=JavaArguments(),
            properties=props,
            deployment=deployment,
            launch_config=launch_config,
            runtime=RuntimeInfo(provider=runtime_provider, port=props.port.value),
        )

    # ------------------------------------------------------------------
    # Identity Writer — write identity file for a single directory
    # Called DURING _execute_plan() (before DB commit) for write-ahead safety.
    # ------------------------------------------------------------------

    def _write_single_identity(
        self,
        dir_path: str,
        uid: str,
        result: ReconciliationResult | None = None,
        provider: str = "local",
    ) -> None:
        """Write identity to .onx-manager/server.json atomically.
        Per DECISION-2026-09-13, writes exclusively to NEW location.
        """
        self._write_single_identity_atomic(
            dir_path, uid, location="new", result=result, provider=provider
        )

    def _write_single_identity_atomic(
        self,
        dir_path: str,
        uid: str,
        location: str = "new",  # "new" or "legacy"
        result: ReconciliationResult | None = None,
        provider: str = "local",
    ) -> None:
        """Atomic write: write to temp file, then rename over target."""
        try:
            if location == "new":
                write_server_identity(dir_path, uid, provider=provider, fs=self._fs)
            else:
                target_path = str(
                    Path(dir_path) / IDENTITY.identity_dir_legacy / IDENTITY.identity_file
                )
                doc = self._build_identity_doc_legacy(uid)
                content = json.dumps(doc, indent=2).encode("utf-8")
                self._fs.write_binary_atomic(target_path, content)

            if result is not None:
                result.identity_written.append({"path": dir_path, "uid": uid, "location": location})
            logger.debug("Wrote %s identity for %s in %s", location, uid, dir_path)

        except Exception as exc:
            logger.error(
                "Failed to write %s identity for %s in %s: %s",
                location,
                uid,
                dir_path,
                exc,
            )
            raise

    def _build_identity_doc_new(self, uid: str, provider: str = "local") -> dict:
        return {
            "version": IDENTITY.identity_version,
            "uid": uid,
            "server_id": uid,
            "provider": provider,
            "created_at": datetime.now(UTC).isoformat(),
            "manager": IDENTITY.manager_field_new,
            "schema_version": IDENTITY.schema_version,
        }

    def _build_identity_doc_legacy(self, uid: str) -> dict:
        return {
            "version": IDENTITY.identity_version,
            "uid": uid,
            "created_at": datetime.now(UTC).isoformat(),
            "manager": IDENTITY.manager_field_legacy,
            "schema_version": IDENTITY.schema_version,
        }

    def _plan_to_result(self, plan: ReconciliationPlan) -> ReconciliationResult:
        result = ReconciliationResult()
        for pa in plan.actions:
            if pa.action == ActionType.IMPORT:
                result.imported.append(
                    {
                        "path": pa.fs_entry.path,
                        "uid": pa.identity.uid,
                        "broken": pa.scan.is_broken,
                    }
                )
            elif pa.action == ActionType.UPDATE_BROKEN:
                result.broken.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                        "reasons": pa.scan.broken_reasons,
                    }
                )
            elif (
                pa.action == ActionType.UPDATE_REPAIRED or pa.action == ActionType.UPDATE_DEPLOYMENT
            ):
                result.updated.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                    }
                )
            elif pa.action == ActionType.MARK_MISSING:
                result.missing.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                    }
                )
            elif pa.action == ActionType.DELETE:
                result.deleted.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                    }
                )
            elif pa.action == ActionType.UNCHANGED:
                result.unchanged.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                    }
                )
            elif pa.action == ActionType.IGNORE:
                result.ignored.append(
                    {
                        "path": pa.fs_entry.path,
                    }
                )
            elif pa.action == ActionType.INVALID_IDENTITY:
                result.invalid_identity.append(
                    {
                        "path": pa.fs_entry.path,
                        "error": pa.identity.error,
                    }
                )
            elif pa.action == ActionType.REPAIR_IDENTITY:
                result.ignored.append(
                    {
                        "path": pa.fs_entry.path,
                        "reason": "Identity will be repaired and rescanned",
                    }
                )
            elif pa.action == ActionType.HEAL_IDENTITY:
                result.identity_healed.append(
                    {
                        "server_id": str(pa.db_server.id),
                        "name": pa.db_server.name,
                        "path": pa.fs_entry.path,
                        "provider": (
                            pa.db_server.runtime.provider
                            if pa.db_server.runtime and pa.db_server.runtime.provider
                            else default_provider_for_platform()
                        ),
                    }
                )
        return result

    def _log_summary(self, result: ReconciliationResult) -> None:
        logger.info(
            "Reconciliation done: %d imported, %d updated, %d deleted, "
            "%d missing, %d broken, %d unchanged, %d ignored, "
            "%d invalid_identity, %d healed, %d errors",
            result.total_imported,
            result.total_updated,
            result.total_deleted,
            result.total_missing,
            result.total_broken,
            result.total_unchanged,
            result.total_ignored,
            result.total_invalid_identity,
            result.total_healed,
            result.total_errors,
        )


# ===================================================================
# Convenience function (backward-compatible)
# ===================================================================


async def reconcile(repo: ServerRepository, dry_run: bool = False) -> ReconciliationResult:
    service = FilesystemReconciliationService(repo)
    return await service.reconcile(dry_run=dry_run)


async def reconcile_now(dry_run: bool = False) -> ReconciliationResult:
    from app.core.persistence.db import database
    from app.modules.server.infrastructure.repository import SQLServerRepository

    async with database.session_factory() as session:
        repo = SQLServerRepository(session)
        service = FilesystemReconciliationService(repo)
        result = await service.reconcile(dry_run=dry_run)
        if not dry_run:
            await session.commit()
        return result
