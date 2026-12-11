"""Consolidated versioning sandbox, materialization, isolation, cleanup & branch-run tests.

Consolidates real behavioral, security, isolation, materialization, cleanup plan,
Bug-3 sandbox reconciliation, atomic config_writer, isolated test runner core lifecycle,
evidence bundle & diagnostics retention, and branch runs / activity API coverage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.command_bus import CommandBus
from app.core.container_hardening import resolve_non_root_user
from app.core.event_bus import EventBus
from app.core.exceptions import (
    NotFoundError,
    ServerModeVersioningDisabledError,
    TestIsolationViolationError,
    UnsupportedBotTechError,
    ValidationError,
)
from app.core.host_state import ensure_host_state_layout
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.core.query_bus import QueryBus
from app.modules.health.infrastructure.crash_analyzer import PatternCrashAnalyzer
from app.modules.monitoring.infrastructure.rcon_client import RCONDeliveryUnknownError
from app.modules.operations.infrastructure.models import OperationModel
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.services.filesystem_reconciliation import (
    FilesystemReconciliationService,
)
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.docker import build_docker_server_cmd
from app.modules.server.infrastructure.repository import SQLServerRepository
from app.modules.versioning.application import (
    AutoCommitLiveChangesCommand,
    ConfirmImportReviewCommand,
    CreateMaterializationCommand,
    DismissImportReviewCommand,
    GetMaterializationFileQuery,
    GetMaterializationsQuery,
    GetMaterializationTreeQuery,
    RemoveMaterializationCommand,
    RevertImportReviewCommand,
    ScanLiveChangesQuery,
    SetMaterializationEditModeCommand,
    WriteMaterializedFileCommand,
)
from app.modules.versioning.application.commands.create_branch import (
    CreateBranchCommand,
    CreateBranchHandler,
)
from app.modules.versioning.application.commands.prune_test_artifacts import (
    PruneTestArtifactsHandler,
)
from app.modules.versioning.application.commands.remove_materialization import (
    cleanup_server_materializations,
)
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.scheduling.admission import reap_stale_reservations
from app.modules.versioning.domain.cleanup import TestCleanupPlan
from app.modules.versioning.domain.deployment import TestServerDeployment
from app.modules.versioning.domain.entities import (
    ImportReview,
    Materialization,
    PersistentDataset,
    Runtime,
    ServerBranch,
    ServerCommit,
    ServerTestRun,
    Tag,
)
from app.modules.versioning.domain.events import TestRunFailedEvent
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.domain.paths import resolve_test_dir
from app.modules.versioning.domain.value_objects import (
    AssertionRulesConfig,
    BotTech,
    BotVerificationConfig,
    BranchStatus,
    CommitManifest,
    ImportReviewStatus,
    MaterializationMode,
    MaterializationStatus,
    PathClassification,
    RuntimeStatus,
    TestRunStatus,
    Tree,
)
from app.modules.versioning.infrastructure.branch_runtime_service import (
    BranchRuntimeService,
    BranchStartRequest,
)
from app.modules.versioning.infrastructure.cleanup import execute_cleanup_plan
from app.modules.versioning.infrastructure.config_writer import write_test_server_properties
from app.modules.versioning.infrastructure.fs_atomic import (
    atomic_replace_dir,
    atomic_replace_file,
    atomic_write_file,
)
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from app.modules.versioning.infrastructure.models import (
    ServerBranchModel,
    ServerDataTemplateModel,
    ServerRuntimeModel,
    ServerTestRunModel,
)
from app.modules.versioning.infrastructure.repository import SQLVersioningRepository
from app.modules.versioning.infrastructure.resource_probe import ResourcePreflightProbe
from app.modules.versioning.infrastructure.storage_probe import StorageCapabilityProbe
from app.modules.versioning.infrastructure.test_runner import (
    DockerTestExecutionRunner,
    TestHandle,
    TestSpec,
    stage_file_reflink_or_copy,
)
from app.modules.versioning.infrastructure.tree_writer import write_tree_to_dir
from app.modules.versioning.infrastructure.verifiers import (
    AssertionItem,
    AssertionVerdict,
    SmokeTestVerifier,
    evaluate_common_rules,
)
from app.registration import register_handlers
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_membership,
    seed_principal_api_key,
    seed_server,
    seed_system_state,
    seed_user,
)

# ==============================================================================
# 1. Domain Isolation, Runtime Entity & Atomic Filesystem Infrastructure
# ==============================================================================


class TestMaterializationAndRuntimeDomain:
    def test_materialization_root_allowlist_acceptance_and_rejection(self) -> None:
        mat_tests = Materialization(
            id="mat-1",
            commit_id="c-1",
            server_id="srv-1",
            revision="rev-1",
            root_path=".onx/tests/run-42",
        )
        assert mat_tests.root_path == ".onx/tests/run-42"
        assert mat_tests.mode == MaterializationMode.READONLY

        mat_worktree = Materialization(
            id="mat-2",
            commit_id="c-2",
            server_id="srv-1",
            revision="rev-2",
            root_path=".onx/worktrees/feat-branch",
        )
        assert mat_worktree.root_path == ".onx/worktrees/feat-branch"
        assert mat_worktree.mode == MaterializationMode.READONLY

        for bad_path in (
            "/tmp/arbitrary_dir",
            ".onx/tests/../escaping",
            ".onx/worktrees/../../etc/passwd",
            "live_server_root",
        ):
            with pytest.raises(
                ValueError,
                match="^Materialization root_path must be an isolated .onx/tests directory",
            ):
                Materialization(
                    id="mat-bad",
                    commit_id="c-1",
                    server_id="srv-1",
                    revision="rev-1",
                    root_path=bad_path,
                )

    def test_materialization_mode_transitions_and_removed_guard(self) -> None:
        mat = Materialization(
            id="mat-mode",
            commit_id="c-1",
            server_id="srv-1",
            revision="rev-1",
            root_path=".onx/worktrees/wt-1",
        )
        assert mat.mode == MaterializationMode.READONLY
        mat.mark_ready()
        assert mat.status == MaterializationStatus.READY

        mat.set_mode(MaterializationMode.EDITABLE)
        assert mat.mode == MaterializationMode.EDITABLE

        mat.set_mode(MaterializationMode.READONLY)
        assert mat.mode == MaterializationMode.READONLY

        mat.mark_removed()
        assert mat.status == MaterializationStatus.REMOVED
        with pytest.raises(ValueError, match="Cannot set edit mode on removed materialization"):
            mat.set_mode(MaterializationMode.EDITABLE)

    def test_persistent_dataset_write_path_boundary_validation(self) -> None:
        mat = Materialization(
            id="mat-class",
            commit_id="c-1",
            server_id="srv-1",
            revision="rev-1",
            root_path=".onx/worktrees/wt-1",
            path_classification={
                "server.properties": PathClassification.TRACKED,
                "world/level.dat": PathClassification.PERSISTENT,
                "logs/latest.log": PathClassification.GENERATED,
            },
        )
        assert mat.path_classification["server.properties"] == PathClassification.TRACKED
        assert mat.path_classification["world/level.dat"] == PathClassification.PERSISTENT
        assert mat.path_classification["logs/latest.log"] == PathClassification.GENERATED

        tree = Tree.from_manifest(
            CommitManifest(
                server_type="paper",
                minecraft_version="1.21.1",
                configs={"server.properties": "motd=Test"},
                mods=[{"filename": "mods/jei.jar"}],
            )
        )
        dataset = PersistentDataset(
            id="ds-1",
            runtime_id="rt-1",
            dataset_root="world",
            server_id="srv-1",
        )
        dataset.validate_write_path("region/r.0.0.mca", tracked_tree=tree)

        with pytest.raises(ValueError, match="overlaps tracked configuration in Tree"):
            dataset.validate_write_path("server.properties", tracked_tree=tree)

        with pytest.raises(ValueError, match="overlaps tracked mod in Tree"):
            dataset.validate_write_path("mods/jei.jar", tracked_tree=tree)

    def test_import_review_state_machine_terminality(self) -> None:
        review_confirm = ImportReview(
            id="rev-1",
            server_id="srv-1",
            commit_id="c-1",
            branch_name="master",
            status=ImportReviewStatus.PENDING,
            changes=[{"path": "server.properties"}],
        )
        review_confirm.confirm()
        assert review_confirm.status == ImportReviewStatus.CONFIRMED
        with pytest.raises(ValueError, match="Cannot confirm terminal import review"):
            review_confirm.confirm()
        with pytest.raises(ValueError, match="Cannot dismiss terminal import review"):
            review_confirm.dismiss()
        with pytest.raises(ValueError, match="Cannot revert terminal import review"):
            review_confirm.revert("c-rev-0")

        review_dismiss = ImportReview(
            id="rev-2", server_id="srv-1", commit_id="c-2", branch_name="master"
        )
        review_dismiss.dismiss()
        assert review_dismiss.status == ImportReviewStatus.DISMISSED
        with pytest.raises(ValueError, match="Cannot confirm terminal import review"):
            review_dismiss.confirm()

        review_revert = ImportReview(
            id="rev-3", server_id="srv-1", commit_id="c-3", branch_name="master"
        )
        review_revert.revert("c-revert-id")
        assert review_revert.status == ImportReviewStatus.REVERTED
        assert review_revert.revert_commit_id == "c-revert-id"
        with pytest.raises(ValueError, match="Cannot dismiss terminal import review"):
            review_revert.dismiss()

    def test_runtime_commit_id_immutability_and_mutable_ref_rejection(self) -> None:
        rt = Runtime(id="rt-002", commit_id="commit-abc1234")
        with pytest.raises(ValueError, match="Runtime commit_id is immutable"):
            rt.commit_id = "commit-diff5678"

        for mutable_ref in ("branch:develop", "refs/heads/main"):
            with pytest.raises(
                ValueError, match="Runtime cannot bind directly to a mutable branch"
            ):
                Runtime(id="rt-bad", commit_id=mutable_ref)

    def test_runtime_lifecycle_transitions(self) -> None:
        rt_ok = Runtime(id="rt-ok", commit_id="commit-1111")
        assert rt_ok.status == RuntimeStatus.STARTING
        rt_ok.mark_running(container_id="cont-123", pid=4567, port=25565)
        assert rt_ok.status == RuntimeStatus.RUNNING
        assert rt_ok.container_id == "cont-123"
        assert rt_ok.pid == 4567
        assert rt_ok.port == 25565
        rt_ok.mark_terminated(exit_code=0)
        assert rt_ok.status == RuntimeStatus.TERMINATED
        assert rt_ok.exit_code == 0
        assert rt_ok.stopped_at is not None

        rt_crash = Runtime(id="rt-crash", commit_id="commit-2222")
        rt_crash.mark_running(container_id="cont-456")
        rt_crash.mark_crashed(exit_code=137, oom_killed=True)
        assert rt_crash.status == RuntimeStatus.CRASHED
        assert rt_crash.exit_code == 137
        assert rt_crash.oom_killed is True
        assert rt_crash.stopped_at is not None


class TestAtomicFilesystemAndConfigWriter:
    def test_atomic_write_and_replace_file(self, tmp_path: Path) -> None:
        target_file = tmp_path / "test.txt"
        atomic_write_file(target_file, b"hello atomic world")
        assert target_file.read_bytes() == b"hello atomic world"

        src_file = tmp_path / "src.txt"
        atomic_write_file(src_file, b"updated atomic content")
        atomic_replace_file(src_file, target_file)
        assert target_file.read_bytes() == b"updated atomic content"

    def test_atomic_replace_dir(self, tmp_path: Path) -> None:
        dest_dir = tmp_path / "dest"
        dest_dir.mkdir()
        (dest_dir / "old_file.txt").write_text("old content", encoding="utf-8")

        new_content_dir = tmp_path / "src"
        new_content_dir.mkdir()
        (new_content_dir / "new_file.txt").write_text("new content", encoding="utf-8")

        atomic_replace_dir(new_content_dir, dest_dir)

        assert dest_dir.exists()
        assert not (dest_dir / "old_file.txt").exists()
        assert (dest_dir / "new_file.txt").read_text(encoding="utf-8") == "new content"
        assert not new_content_dir.exists()

    def test_write_tree_to_dir_roundtrip_traversal_and_verify_rollback(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 1. Valid roundtrip
        dest_dir = tmp_path / "worktree"
        tree = Tree.from_manifest(
            CommitManifest(
                server_type="paper",
                minecraft_version="1.21.1",
                configs={
                    "server.properties": "difficulty=hard\npvp=true\n",
                    "config/paper-global.yml": "timings:\n  enabled: true\n",
                },
                mods=[{"filename": "mods/jei.jar", "size": 12345}],
                env_vars={"JAVA_ARGS": "-Xmx4G"},
            )
        )
        write_tree_to_dir(tree, dest_dir)
        assert (dest_dir / "server.properties").read_text(encoding="utf-8") == (
            "difficulty=hard\npvp=true\n"
        )
        assert (dest_dir / "config" / "paper-global.yml").read_text(encoding="utf-8") == (
            "timings:\n  enabled: true\n"
        )

        # 2. Traversal rejection leaves dest absent
        bad_dir = tmp_path / "worktree_bad"
        bad_tree = Tree.from_manifest(
            CommitManifest(
                server_type="vanilla",
                minecraft_version="1.21.1",
                configs={"../evil.txt": "malicious escape"},
            )
        )
        with pytest.raises(ValueError, match="Config path escapes target root"):
            write_tree_to_dir(bad_tree, bad_dir)
        assert not bad_dir.exists()

        # 3. Post-write verify failure preserves live target intact
        live_dir = tmp_path / "worktree_live"
        live_dir.mkdir(parents=True, exist_ok=True)
        sentinel = live_dir / "live_data.txt"
        sentinel.write_text("critical live content", encoding="utf-8")

        orig_read_bytes = Path.read_bytes

        def corrupt_read_bytes(path_obj: Path) -> bytes:
            if path_obj.name == "server.properties":
                return b"corrupted content"
            return orig_read_bytes(path_obj)

        monkeypatch.setattr(Path, "read_bytes", corrupt_read_bytes)
        with pytest.raises(RuntimeError, match="Post-write verify failed: content mismatch"):
            write_tree_to_dir(
                Tree.from_manifest(
                    CommitManifest(
                        server_type="paper",
                        minecraft_version="1.21.1",
                        configs={"server.properties": "difficulty=hard\n"},
                    )
                ),
                live_dir,
                verify=True,
            )

        assert live_dir.exists()
        assert sentinel.read_text(encoding="utf-8") == "critical live content"

    def test_config_writer_uses_atomic_write(self, tmp_path: Path) -> None:
        test_dir = str(tmp_path / ".onx" / "tests" / "test-12345")
        os.makedirs(test_dir, exist_ok=True)
        deployment = TestServerDeployment(test_id="test-12345", test_dir=test_dir)

        with patch("app.modules.server.infrastructure.fs.local_fs.write_text_atomic") as mock_at:
            write_test_server_properties(deployment, server_port=25565)
            assert mock_at.call_count == 2
            paths_written = [call.args[0] for call in mock_at.call_args_list]
            assert any(p.endswith("server.properties") for p in paths_written)
            assert any(p.endswith("eula.txt") for p in paths_written)

    def test_config_writer_enforces_offline_isolation_and_guards_production(
        self, tmp_path: Path
    ) -> None:
        import typing

        from app.modules.server.domain.value_objects import ServerDeployment

        # Forces online-mode=false & enforce-secure-profile=false while preserving prod file
        prod_dir = tmp_path / "servers" / "prod-srv-1"
        prod_dir.mkdir(parents=True)
        prod_props = prod_dir / "server.properties"
        prod_bytes = b"online-mode=true\nenforce-secure-profile=true\nserver-port=25565\n"
        prod_props.write_bytes(prod_bytes)

        test_dir = tmp_path / ".onx" / "tests" / "test-offline-1"
        test_dir.mkdir(parents=True)
        deployment = TestServerDeployment(test_id="test-offline-1", test_dir=str(test_dir))
        written = write_test_server_properties(
            deployment,
            base_properties={"online-mode": "true", "enforce-secure-profile": "true", "motd": "T"},
        )
        content = Path(written).read_text(encoding="utf-8")
        assert "online-mode=false" in content and "enforce-secure-profile=false" in content
        assert "online-mode=true" not in content and "motd=T" in content
        assert "eula=true" in (test_dir / "eula.txt").read_text(encoding="utf-8")
        assert prod_props.read_bytes() == prod_bytes

        # Rejects production ServerDeployment & non-isolated paths; import-graph stays isolated
        with pytest.raises(TestIsolationViolationError, match="TestServerDeployment"):
            write_test_server_properties(
                ServerDeployment(root_path="/srv/mc/prod", working_directory=".")  # type: ignore[arg-type]
            )
        assert typing.get_type_hints(write_test_server_properties)["deployment"] is (
            TestServerDeployment
        )
        with pytest.raises(TestIsolationViolationError):
            TestServerDeployment(test_id="evil", test_dir="/data/servers/production-srv-1")

        ver_dir = Path(__file__).resolve().parents[2] / "app" / "modules" / "versioning"
        for py_file in ver_dir.rglob("*.py"):
            src = py_file.read_text(encoding="utf-8")
            assert "UpdateServerConfigCommand" not in src and "update_server_config" not in src


class TestBotConfigResolverAndCompatibility:
    def test_config_layering_precedence_and_no_numeric_ceilings(self) -> None:
        from app.modules.versioning.domain.value_objects import PlacementMode
        from app.modules.versioning.infrastructure.config_resolver import BotConfigResolver

        cfg_global = BotConfigResolver.resolve_config("vanilla")
        assert (cfg_global.bot_count, cfg_global.duration_minutes) == (10, 15)
        assert cfg_global.placement_mode == PlacementMode.SIDECAR
        assert cfg_global.bot_tech == BotTech.MINEFLAYER

        srv_cfg = {"bot_count": 25, "duration_minutes": 30}
        cfg_srv = BotConfigResolver.resolve_config("vanilla", server_bot_settings=srv_cfg)
        assert (cfg_srv.bot_count, cfg_srv.duration_minutes) == (25, 30)

        cfg_run = BotConfigResolver.resolve_config(
            "vanilla",
            server_bot_settings=srv_cfg,
            run_overrides={
                "bot_count": 500,
                "duration_minutes": 240,
                "placement_mode": "in_container",
            },
        )
        assert (cfg_run.bot_count, cfg_run.duration_minutes) == (500, 240)
        assert cfg_run.placement_mode == PlacementMode.IN_CONTAINER

        for bad in (
            {"bot_count": 0},
            {"duration_minutes": -5},
            {"bot_tech": "invalid_tech"},
            {"placement_mode": "floating"},
        ):
            with pytest.raises(ValidationError):
                BotConfigResolver.resolve_config("vanilla", run_overrides=bad)

    @pytest.mark.parametrize("server_type", ["paper", "purpur"])
    def test_auto_resolution_paper_family_uses_fakeplayer_next(self, server_type: str) -> None:
        from app.modules.versioning.infrastructure.config_resolver import BotConfigResolver

        cfg = BotConfigResolver.resolve_config(server_type, run_overrides={"bot_tech": "auto"})
        assert cfg.bot_tech == BotTech.FAKEPLAYER_NEXT
        explicit_mf = BotConfigResolver.resolve_config(
            server_type, run_overrides={"bot_tech": "mineflayer"}
        )
        assert explicit_mf.bot_tech == BotTech.MINEFLAYER

    @pytest.mark.parametrize(
        "server_type",
        ["folia", "pufferfish", "vanilla", "forge", "fabric", "neoforge", "spigot", "bukkit"],
    )
    def test_auto_resolution_non_paper_uses_mineflayer(self, server_type: str) -> None:
        from app.modules.versioning.infrastructure.config_resolver import BotConfigResolver

        cfg = BotConfigResolver.resolve_config(server_type, run_overrides={"bot_tech": "auto"})
        assert cfg.bot_tech == BotTech.MINEFLAYER

    @pytest.mark.parametrize("server_type", ["forge", "fabric", "folia", "pufferfish"])
    def test_explicit_fakeplayer_next_rejected_on_unsupported_loaders(
        self, server_type: str
    ) -> None:
        from app.modules.versioning.infrastructure.config_resolver import BotConfigResolver

        with pytest.raises(UnsupportedBotTechError) as exc_info:
            BotConfigResolver.resolve_config(
                server_type, run_overrides={"bot_tech": "fakeplayer_next"}
            )
        err = exc_info.value
        assert err.code == "UNSUPPORTED_BOT_TECH_FOR_SERVER_TYPE"
        assert err.http_status == 400
        assert "fakeplayer_next" in err.message and server_type in err.message

    def test_compatibility_artifact_validation_and_strategy_matrix(self, tmp_path: Path) -> None:
        import zipfile

        from app.modules.versioning.infrastructure.compatibility import (
            PLACEHOLDER_ARTIFACT,
            VerificationMode,
            is_fakeplayer_artifact_usable,
            resolve_verification_strategy,
        )

        # Missing, placeholder, and corrupt artifacts rejected; valid ZIP JAR accepted
        assert is_fakeplayer_artifact_usable(None)[0] is False
        assert is_fakeplayer_artifact_usable(tmp_path / "missing.jar")[0] is False

        placeholder = tmp_path / "placeholder.jar"
        placeholder.write_bytes(PLACEHOLDER_ARTIFACT)
        assert is_fakeplayer_artifact_usable(placeholder)[0] is False

        valid_jar = tmp_path / "fakeplayer-valid.jar"
        with zipfile.ZipFile(valid_jar, "w", compression=zipfile.ZIP_STORED) as zf:
            zf.writestr("plugin.yml", "name: FakePlayer\nversion: 1.0\n" + "x" * 1_100_000)
        assert is_fakeplayer_artifact_usable(valid_jar) == (True, None)

        # Paper/Purpur with placeholder downgrades to smoke_test; valid artifact uses full_bot
        downgraded = resolve_verification_strategy(
            "paper", "1.21.4", BotTech.AUTO, artifact_path=placeholder
        )
        assert downgraded.mode == VerificationMode.SMOKE_TEST
        assert downgraded.driver == "none"
        assert downgraded.downgraded_from == "fakeplayer_next"
        assert downgraded.artifact_ok is False

        ok_paper = resolve_verification_strategy(
            "purpur", "1.21.4", BotTech.AUTO, artifact_path=valid_jar
        )
        assert ok_paper.mode == VerificationMode.FULL_BOT
        assert ok_paper.driver == "fakeplayer_next"

        # Non-Paper fakeplayer_next downgrades; Forge AUTO uses smoke; Vanilla 1.20.4 vs 1.20.5+
        non_paper = resolve_verification_strategy("fabric", "1.20.4", BotTech.FAKEPLAYER_NEXT)
        assert non_paper.mode == VerificationMode.SMOKE_TEST
        assert non_paper.downgraded_from == "fakeplayer_next"

        forge_auto = resolve_verification_strategy("forge", "1.20.4", BotTech.AUTO)
        assert forge_auto.mode == VerificationMode.SMOKE_TEST and forge_auto.driver == "none"
        forge_mf = resolve_verification_strategy("neoforge", "1.21.1", BotTech.MINEFLAYER)
        assert forge_mf.mode == VerificationMode.FULL_BOT and forge_mf.driver == "mineflayer"

        exotic = resolve_verification_strategy("bedrock", "1.20.4", BotTech.AUTO)
        assert exotic.mode == VerificationMode.SMOKE_TEST

        v1204 = resolve_verification_strategy("vanilla", "1.20.4", BotTech.AUTO)
        assert v1204.mode == VerificationMode.FULL_BOT and v1204.driver == "mineflayer"
        v1211 = resolve_verification_strategy("fabric", "1.21.1", BotTech.AUTO)
        assert v1211.mode == VerificationMode.SMOKE_TEST and v1211.driver == "none"
        v1211_exp = resolve_verification_strategy("fabric", "1.21.1", BotTech.MINEFLAYER)
        assert v1211_exp.mode == VerificationMode.FULL_BOT and v1211_exp.driver == "mineflayer"


# ==============================================================================
# 2. Materialization & Import-Review Commands + API
# ==============================================================================


async def _seed_stage_c_server(
    tmp_path: Path,
    *,
    server_id: str,
    commit_id: str,
    initial_motd: str,
    include_tag: bool = False,
) -> Path:
    server_dir = tmp_path / f"server_{server_id}"
    server_dir.mkdir(parents=True, exist_ok=True)
    (server_dir / "server.properties").write_text("difficulty=easy\nmotd=Live\n", encoding="utf-8")
    (server_dir / "config").mkdir(parents=True, exist_ok=True)
    (server_dir / "config" / "paper-global.yml").write_text("timings: false\n", encoding="utf-8")

    await seed_server(
        server_id,
        f"StageC-{server_id}",
        server_dir,
        mode="advanced",
        status="STOPPED",
    )
    async with database.session_factory() as session:
        repo = SQLVersioningRepository(session)
        manifest = CommitManifest(
            server_type="paper",
            minecraft_version="1.21.1",
            configs={
                "server.properties": f"difficulty=easy\nmotd={initial_motd}\n",
                "config/paper-global.yml": "timings: false\n",
            },
            mods=[],
            env_vars={"JAVA_ARGS": "-Xmx2G"},
        )
        await repo.save_commit(
            ServerCommit(
                id=commit_id,
                server_id=server_id,
                message="Initial commit",
                manifest=manifest,
                parent_commit_ids=[],
            )
        )
        await repo.save_branch(
            ServerBranch(
                id=f"b-{server_id}-main",
                server_id=server_id,
                name="main",
                head_commit_id=commit_id,
                status=BranchStatus.ACTIVE,
            )
        )
        if include_tag:
            await repo.save_tag(
                Tag(
                    id=f"tag-{server_id}-v1",
                    server_id=server_id,
                    name="v1.0.0",
                    commit_id=commit_id,
                )
            )
        await session.commit()
    return server_dir


@pytest.fixture
def stage_c_buses() -> tuple[CommandBus, QueryBus, EventBus]:
    cb, qb, eb = CommandBus(), QueryBus(), EventBus()
    register_handlers(cb, qb, eb)
    return cb, qb, eb


class TestMaterializationCommands:
    async def test_materialize_from_commit_branch_tag_and_unknown_rejection(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, _, _ = stage_c_buses
        server_dir = await _seed_stage_c_server(
            tmp_path,
            server_id="srv-c-1",
            commit_id="c-initial",
            initial_motd="Initial",
            include_tag=True,
        )

        res_commit = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        assert res_commit.success
        assert res_commit.data["commit_id"] == "c-initial"
        assert res_commit.data["mode"] == MaterializationMode.READONLY.value
        assert res_commit.data["status"] == MaterializationStatus.READY.value
        assert (server_dir / res_commit.data["root_path"] / "server.properties").read_text(
            encoding="utf-8"
        ) == "difficulty=easy\nmotd=Initial\n"

        res_branch = await cb.send(
            CreateMaterializationCommand(server_id="srv-c-1", revision_type="branch", ref="main")
        )
        assert res_branch.success and res_branch.data["commit_id"] == "c-initial"

        res_tag = await cb.send(
            CreateMaterializationCommand(server_id="srv-c-1", revision_type="tag", ref="v1.0.0")
        )
        assert res_tag.success and res_tag.data["commit_id"] == "c-initial"

        res_bad = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="nonexistent-rev"
            )
        )
        assert not res_bad.success

    async def test_lazy_staleness_on_branch_advance(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, qb, _ = stage_c_buses
        await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        res = await cb.send(
            CreateMaterializationCommand(server_id="srv-c-1", revision_type="branch", ref="main")
        )
        assert res.success
        mat_id = res.data["id"]

        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_commit(
                ServerCommit(
                    id="c-next",
                    server_id="srv-c-1",
                    message="Second commit",
                    manifest=CommitManifest(
                        server_type="paper",
                        minecraft_version="1.21.1",
                        configs={"server.properties": "difficulty=hard\n"},
                    ),
                    parent_commit_ids=["c-initial"],
                )
            )
            branch = await repo.get_branch_by_name("srv-c-1", "main")
            assert branch is not None
            await repo.advance_branch_head_optimistic(branch.id, "c-next", "c-initial")
            await session.commit()

        mats = await qb.ask(GetMaterializationsQuery(server_id="srv-c-1"))
        matched = next(m for m in mats if m["id"] == mat_id)
        assert matched["status"] == MaterializationStatus.STALE.value

    async def test_browse_tree_file_and_traversal_rejection(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, qb, _ = stage_c_buses
        await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        res = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        mat_id = res.data["id"]

        tree = await qb.ask(
            GetMaterializationTreeQuery(server_id="srv-c-1", materialization_id=mat_id)
        )
        assert any(item["path"] == "server.properties" for item in tree["entries"])
        assert any(item["path"] == "config/paper-global.yml" for item in tree["entries"])

        file_res = await qb.ask(
            GetMaterializationFileQuery(
                server_id="srv-c-1", materialization_id=mat_id, path="server.properties"
            )
        )
        assert file_res["content"] == "difficulty=easy\nmotd=Initial\n"
        assert file_res["encoding"] == "utf-8"

        with pytest.raises(ValidationError, match="Path escapes materialization root"):
            await qb.ask(
                GetMaterializationFileQuery(
                    server_id="srv-c-1", materialization_id=mat_id, path="../escaping.txt"
                )
            )

    async def test_edit_mode_and_tracked_vs_persistent_write_guards(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, _, _ = stage_c_buses
        server_dir = await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        res = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        mat_id = res.data["id"]

        write_fail = await cb.send(
            WriteMaterializedFileCommand(
                server_id="srv-c-1",
                materialization_id=mat_id,
                path="server.properties",
                content="difficulty=peaceful\n",
            )
        )
        assert not write_fail.success
        assert "read-only" in (write_fail.error or "").lower()

        mode_res = await cb.send(
            SetMaterializationEditModeCommand(
                server_id="srv-c-1", materialization_id=mat_id, enabled=True
            )
        )
        assert mode_res.success
        assert mode_res.data["mode"] == MaterializationMode.EDITABLE.value

        write_world = await cb.send(
            WriteMaterializedFileCommand(
                server_id="srv-c-1",
                materialization_id=mat_id,
                path="world/level.dat",
                content="binary data",
            )
        )
        assert not write_world.success
        assert "non-tracked" in (write_world.error or "").lower()

        write_ok = await cb.send(
            WriteMaterializedFileCommand(
                server_id="srv-c-1",
                materialization_id=mat_id,
                path="server.properties",
                content="difficulty=peaceful\n",
            )
        )
        assert write_ok.success
        assert (server_dir / res.data["root_path"] / "server.properties").read_text(
            encoding="utf-8"
        ) == "difficulty=peaceful\n"

    @pytest.mark.skipif(os.name != "posix", reason="Symlink escape test requires POSIX")
    async def test_materialization_file_symlink_escape_rejection(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, qb, _ = stage_c_buses
        await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        res = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        mat_id = res.data["id"]
        mat_root = Path(res.data["root_path"])

        outside_file = tmp_path / "outside_secret.txt"
        outside_file.write_text("top secret host content", encoding="utf-8")
        (mat_root / "escaped_link.txt").symlink_to(outside_file)

        async with database.session_factory() as session:
            v_repo = SQLVersioningRepository(session)
            mat = await v_repo.get_materialization(mat_id)
            assert mat is not None
            mat.path_classification["escaped_link.txt"] = PathClassification.TRACKED
            await v_repo.save_materialization(mat)
            await session.commit()

        with pytest.raises(ValidationError, match="Path escapes materialization root"):
            await qb.ask(
                GetMaterializationFileQuery(
                    server_id="srv-c-1", materialization_id=mat_id, path="escaped_link.txt"
                )
            )

        await cb.send(
            SetMaterializationEditModeCommand(
                server_id="srv-c-1", materialization_id=mat_id, enabled=True
            )
        )
        write_res = await cb.send(
            WriteMaterializedFileCommand(
                server_id="srv-c-1",
                materialization_id=mat_id,
                path="escaped_link.txt",
                content="overwrite attempt",
            )
        )
        assert not write_res.success
        assert "escapes materialization root" in (write_res.error or "")
        assert outside_file.read_text(encoding="utf-8") == "top secret host content"

    async def test_remove_and_cleanup_server_materializations(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, _, eb = stage_c_buses
        server_dir = await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        res1 = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        res2 = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        res3 = await cb.send(
            CreateMaterializationCommand(
                server_id="srv-c-1", revision_type="commit", ref="c-initial"
            )
        )
        dir1 = server_dir / res1.data["root_path"]
        dir2 = server_dir / res2.data["root"]
        dir3 = server_dir / res3.data["root"]
        assert dir1.exists() and dir2.exists() and dir3.exists()

        # Single remove command
        rem_res = await cb.send(
            RemoveMaterializationCommand(server_id="srv-c-1", materialization_id=res1.data["id"])
        )
        assert rem_res.success
        assert not dir1.exists()

        # Bulk server cleanup hook
        await cleanup_server_materializations("srv-c-1", eb)
        assert not dir2.exists()
        assert not dir3.exists()

        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            mats = await repo.list_materializations("srv-c-1")
            assert len(mats) == 3
            assert all(m.status == MaterializationStatus.REMOVED for m in mats)

    async def test_scan_live_changes_determinism_fallbacks_and_unversioned(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        _, qb, _ = stage_c_buses
        server_dir = await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        (server_dir / "server.properties").write_text(
            "difficulty=hard\nmotd=ModifiedLive\n", encoding="utf-8"
        )
        (server_dir / "config" / "custom.json").write_text('{"key": "val"}', encoding="utf-8")

        scan1 = await qb.ask(ScanLiveChangesQuery(server_id="srv-c-1", source="main"))
        scan2 = await qb.ask(ScanLiveChangesQuery(server_id="srv-c-1", source="main"))
        assert scan1 == scan2

        paths_changed = [c["path"] for c in scan1["changes"]]
        assert "server.properties" in paths_changed
        assert "config/custom.json" in paths_changed

        # Pseudo-source 'server' and empty source resolve to 'main'
        assert await qb.ask(ScanLiveChangesQuery(server_id="srv-c-1", source="server")) == scan1
        assert await qb.ask(ScanLiveChangesQuery(server_id="srv-c-1", source="")) == scan1

        with pytest.raises(NotFoundError):
            await qb.ask(ScanLiveChangesQuery(server_id="srv-c-1", source="non-existent-branch"))

        # Unversioned server returns empty scan result
        await seed_server(
            "srv-unversioned",
            "UnversionedServer",
            str(tmp_path / "empty_dir"),
            port=25566,
            status="STOPPED",
        )
        res = await qb.ask(ScanLiveChangesQuery(server_id="srv-unversioned", source="server"))
        assert res == {"changes": [], "auto_commit": None}

    async def test_auto_commit_confirm_and_revert_restores_live(
        self, stage_c_buses: tuple[CommandBus, QueryBus, EventBus], tmp_path: Path
    ) -> None:
        cb, _, _ = stage_c_buses
        server_dir = await _seed_stage_c_server(
            tmp_path, server_id="srv-c-1", commit_id="c-initial", initial_motd="Initial"
        )

        with (
            patch(
                "app.modules.versioning.infrastructure.storage_probe."
                "StorageCapabilityProbe.assert_supports_reflink"
            ),
            patch(
                "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                "BtrfsZfsSnapshotDriver.create_snapshot",
                return_value=1024,
            ),
        ):
            # 1. Auto-commit + confirm lifecycle
            (server_dir / "server.properties").write_text("difficulty=normal\n", encoding="utf-8")
            ac_res = await cb.send(AutoCommitLiveChangesCommand(server_id="srv-c-1", branch="main"))
            assert ac_res.success
            review_id = ac_res.data["review_id"]
            commit_id = ac_res.data["commit_id"]
            assert review_id and commit_id

            async with database.session_factory() as session:
                branch = await SQLVersioningRepository(session).get_branch_by_name(
                    "srv-c-1", "main"
                )
                assert branch is not None and branch.head_commit_id == commit_id

            conf_res = await cb.send(
                ConfirmImportReviewCommand(server_id="srv-c-1", review_id=review_id)
            )
            assert conf_res.success
            assert conf_res.data["status"] == ImportReviewStatus.CONFIRMED.value

            # Dismiss on terminal review fails
            dis_fail = await cb.send(
                DismissImportReviewCommand(server_id="srv-c-1", review_id=review_id)
            )
            assert not dis_fail.success

            # 2. Auto-commit + revert restores parent commit content on live disk
            (server_dir / "server.properties").write_text("difficulty=extreme\n", encoding="utf-8")
            ac_res2 = await cb.send(
                AutoCommitLiveChangesCommand(server_id="srv-c-1", branch="main")
            )
            assert ac_res2.success
            rev_res = await cb.send(
                RevertImportReviewCommand(server_id="srv-c-1", review_id=ac_res2.data["review_id"])
            )
            assert rev_res.success
            assert rev_res.data["status"] == ImportReviewStatus.REVERTED.value
            assert (server_dir / "server.properties").read_text(encoding="utf-8") == (
                "difficulty=normal\n"
            )

            async with database.session_factory() as session:
                branch = await SQLVersioningRepository(session).get_branch_by_name(
                    "srv-c-1", "main"
                )
                assert branch is not None
                assert branch.head_commit_id == rev_res.data["revert_commit_id"]


@pytest.mark.skipif(
    os.name != "posix",
    reason="Advanced versioning API routes require a POSIX host; Windows remains Simple-only",
)
class TestMaterializationAndImportReviewAPI:
    @staticmethod
    async def _headers(permissions: list[str]) -> dict[str, str]:
        is_viewer = permissions == ["server:version:read"]
        user_id = "usr-viewer" if is_viewer else "usr-test"
        role = "viewer" if is_viewer else "server_admin"
        return await seed_principal_api_key(user_id, role=role, permissions=permissions)

    async def _seed_api_env(self, tmp_path: Path) -> tuple[str, Path]:
        srv_id = "srv-c-api"
        server_dir = await _seed_stage_c_server(
            tmp_path, server_id=srv_id, commit_id="c-api-initial", initial_motd="InitialAPI"
        )
        await seed_membership("mem-c-admin", srv_id, "usr-test", "server_admin")
        await seed_membership("mem-c-viewer", srv_id, "usr-viewer", "viewer")
        return srv_id, server_dir

    async def test_materialization_api_lifecycle(self, tmp_path: Path) -> None:
        srv_id, _ = await self._seed_api_env(tmp_path)
        app, _, _, _ = build_test_app()
        base = f"/api/v1/servers/{srv_id}/versioning/materializations"

        async with open_test_client(app) as client:
            # 1. Unauthenticated -> 401
            res = await client.post(
                base, json={"revision_type": "commit", "ref": "c-api-initial", "mode": "readonly"}
            )
            assert res.status_code == 401

            # 2. Create readonly materialization -> 201
            res = await client.post(
                base,
                json={"revision_type": "commit", "ref": "c-api-initial", "mode": "readonly"},
                headers=await self._headers(["server:version:commit"]),
            )
            assert res.status_code == 201
            data = res.json()
            mat_id = data["materialization_id"]
            assert data["mode"] == "readonly"
            assert data["status"] == "ready"

            # 3. List, tree, file read with read permission
            read_h = await self._headers(["server:version:read"])
            commit_h = await self._headers(["server:version:commit"])

            res = await client.get(base, headers=read_h)
            assert res.status_code == 200
            assert [i["id"] for i in res.json()] == [mat_id]

            res = await client.get(f"{base}/{mat_id}/tree", headers=read_h)
            assert res.status_code == 200
            assert any(e["path"] == "server.properties" for e in res.json()["entries"])

            res = await client.get(f"{base}/{mat_id}/files?path=server.properties", headers=read_h)
            assert res.status_code == 200
            assert res.json()["encoding"] == "utf-8"
            assert "InitialAPI" in res.json()["content"]

            # 4. Write when readonly -> 409; toggle edit-mode -> write 200 -> delete 200
            res = await client.put(
                f"{base}/{mat_id}/files",
                json={"path": "server.properties", "content": "difficulty=peaceful\n"},
                headers=commit_h,
            )
            assert res.status_code == 409

            res = await client.post(
                f"{base}/{mat_id}/edit-mode", json={"enabled": True}, headers=commit_h
            )
            assert res.status_code == 200
            assert res.json()["mode"] == "editable"

            res = await client.put(
                f"{base}/{mat_id}/files",
                json={"path": "server.properties", "content": "difficulty=peaceful\n"},
                headers=commit_h,
            )
            assert res.status_code == 200
            assert res.json()["path"] == "server.properties"

            res = await client.delete(f"{base}/{mat_id}", headers=commit_h)
            assert res.status_code == 200

    async def test_materialization_file_size_cap_413(self, tmp_path: Path) -> None:
        srv_id, _ = await self._seed_api_env(tmp_path)
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_commit(
                ServerCommit(
                    id="c-api-big",
                    server_id=srv_id,
                    message="Big file commit",
                    manifest=CommitManifest(
                        server_type="paper",
                        minecraft_version="1.21.1",
                        configs={"big.dat": "x" * (1024 * 1024 + 1)},
                    ),
                    parent_commit_ids=["c-api-initial"],
                )
            )
            await session.commit()

        app, _, _, _ = build_test_app()
        base = f"/api/v1/servers/{srv_id}/versioning/materializations"
        async with open_test_client(app) as client:
            res = await client.post(
                base,
                json={"revision_type": "commit", "ref": "c-api-big", "mode": "readonly"},
                headers=await self._headers(["server:version:commit"]),
            )
            assert res.status_code == 201
            mat_id = res.json()["materialization_id"]

            res = await client.get(
                f"{base}/{mat_id}/files?path=big.dat",
                headers=await self._headers(["server:version:read"]),
            )
            assert res.status_code == 413
            assert "big.dat" in res.json()["detail"]

    async def test_import_review_api_scan_confirm_dismiss_and_revert(self, tmp_path: Path) -> None:
        srv_id, server_dir = await self._seed_api_env(tmp_path)
        app, _, _, _ = build_test_app()
        base = f"/api/v1/servers/{srv_id}/versioning/import-review"
        read_h = await self._headers(["server:version:read"])
        commit_h = await self._headers(["server:version:commit"])

        with (
            patch(
                "app.modules.versioning.infrastructure.storage_probe."
                "StorageCapabilityProbe.assert_supports_reflink"
            ),
            patch(
                "app.modules.versioning.infrastructure.btrfs_zfs_driver."
                "BtrfsZfsSnapshotDriver.create_snapshot",
                return_value=1024,
            ),
        ):
            async with open_test_client(app) as client:
                # Cycle 1: Scan + auto-commit + confirm + duplicate confirm 409
                (server_dir / "server.properties").write_text(
                    "difficulty=hard\nmotd=LiveAPIMod\n", encoding="utf-8"
                )
                res = await client.post(f"{base}/scan", json={"source": "main"}, headers=read_h)
                assert res.status_code == 200
                assert any(c["path"] == "server.properties" for c in res.json()["changes"])

                res = await client.post(
                    f"{base}/auto-commit", json={"branch": "main"}, headers=commit_h
                )
                assert res.status_code == 201
                review_id = res.json()["review_id"]
                assert review_id

                res = await client.post(f"{base}/{review_id}/confirm", headers=commit_h)
                assert res.status_code == 200 and res.json()["status"] == "confirmed"

                res = await client.post(f"{base}/{review_id}/confirm", headers=commit_h)
                assert res.status_code == 409

                # Cycle 2: Dismiss
                (server_dir / "server.properties").write_text(
                    "difficulty=hard\nmotd=DismissMe\n", encoding="utf-8"
                )
                res = await client.post(
                    f"{base}/auto-commit", json={"branch": "main"}, headers=commit_h
                )
                assert res.status_code == 201
                res_dis = await client.post(
                    f"{base}/{res.json()['review_id']}/dismiss", headers=commit_h
                )
                assert res_dis.status_code == 200 and res_dis.json()["status"] == "dismissed"

                # Cycle 3: Revert
                (server_dir / "server.properties").write_text(
                    "difficulty=hard\nmotd=RevertMe\n", encoding="utf-8"
                )
                res = await client.post(
                    f"{base}/auto-commit", json={"branch": "main"}, headers=commit_h
                )
                assert res.status_code == 201
                res_rev = await client.post(
                    f"{base}/{res.json()['review_id']}/revert", headers=commit_h
                )
                assert res_rev.status_code == 200 and res_rev.json()["status"] == "reverted"


# ==============================================================================
# 3. Cleanup Plan, Canonical Path Derivation & Artifact Retention
# ==============================================================================


class TestCleanupPlanAndRetention:
    def test_resolve_test_dir_canonical_derivation_and_guards(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "server-1"
        server_dir.mkdir(parents=True, exist_ok=True)

        resolved = resolve_test_dir(server_dir, "test-123")
        expected = (server_dir.resolve() / ".onx" / "tests" / "test-123").resolve()
        assert resolved == expected

        match_err = "path separators and traversal tokens are not allowed"
        for bad_id in ("../escaped", "../../../../etc/passwd", ".", "sub/dir", "sub\\dir"):
            with pytest.raises(ValueError, match=match_err):
                resolve_test_dir(server_dir, bad_id)

        for empty_id in ("", "   "):
            with pytest.raises(ValueError, match="test_id cannot be empty"):
                resolve_test_dir(server_dir, empty_id)

        with pytest.raises(ValueError, match="server_dir cannot be empty"):
            resolve_test_dir("", "test-123")

    def test_cleanup_plan_containment_and_security_guards(self, tmp_path: Path) -> None:
        server_a = tmp_path / "srv-a"
        server_b = tmp_path / "srv-b"
        server_a.mkdir()
        server_b.mkdir()
        test_dir_a = resolve_test_dir(server_a, "test-123")
        test_dir_b = resolve_test_dir(server_b, "test-123")

        # Empty or omitted server_dir prohibited
        with pytest.raises(ValueError, match="server_dir cannot be empty"):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="test-123",
                container_name="cnt-1",
                test_dir=test_dir_a,
                server_dir="",
                passed=True,
            )
        with pytest.raises(TypeError):
            TestCleanupPlan.create(  # type: ignore[call-arg]
                server_id="srv-a",
                test_id="test-123",
                container_name="cnt-1",
                test_dir=test_dir_a,
                passed=True,
            )

        # Cross-server test_dir rejected
        with pytest.raises(ValueError, match="Cross-server or mismatching test path detected"):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="test-123",
                container_name="cnt-1",
                test_dir=test_dir_b,
                server_dir=server_a,
                passed=True,
            )

        # Tests-root rejection prevents mass deletion of .onx/tests
        with pytest.raises(ValueError, match="cannot be tests root or metadata directory"):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="tests",
                container_name="cnt-1",
                test_dir=(server_a / ".onx" / "tests").resolve(),
                server_dir=server_a,
                passed=True,
            )

        # Traversal rejected
        with pytest.raises(
            ValueError, match="path separators and traversal tokens are not allowed"
        ):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="../escape",
                container_name="cnt-1",
                test_dir=server_a / ".onx" / "tests" / "../escape",
                server_dir=server_a,
                passed=True,
            )

        # Leaf mismatch rejected
        with pytest.raises(ValueError, match="must match test identity"):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="test-123",
                container_name="cnt-1",
                test_dir=resolve_test_dir(server_a, "test-456"),
                server_dir=server_a,
                passed=True,
            )

        # Substring bypass rejected
        fake_base = tmp_path / "not.onx" / "tests" / "test-123"
        fake_base.mkdir(parents=True, exist_ok=True)
        with pytest.raises(
            ValueError, match="Test directory must be directly inside '.onx/tests' container"
        ):
            TestCleanupPlan.create(
                server_id="srv-a",
                test_id="test-123",
                container_name="cnt-1",
                test_dir=fake_base,
                server_dir=server_a,
                passed=True,
            )

    def test_cleanup_plan_lifecycle_retention_policies(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "srv-1"

        plan_pass = TestCleanupPlan.create(
            server_id="srv-1",
            test_id="test-pass",
            container_name="cnt-pass",
            test_dir=resolve_test_dir(server_dir, "test-pass"),
            server_dir=server_dir,
            passed=True,
            cancelled=False,
            retention_hours=24.0,
        )
        assert plan_pass.remove_container is True
        assert plan_pass.purge_artifacts is True
        assert plan_pass.reason == "passed_purge"

        plan_fail = TestCleanupPlan.create(
            server_id="srv-1",
            test_id="test-fail",
            container_name="cnt-fail",
            test_dir=resolve_test_dir(server_dir, "test-fail"),
            server_dir=server_dir,
            passed=False,
            cancelled=False,
            retention_hours=24.0,
        )
        assert plan_fail.remove_container is True
        assert plan_fail.purge_artifacts is False
        assert plan_fail.reason == "failed_retention"

        plan_cancel = TestCleanupPlan.create(
            server_id="srv-1",
            test_id="test-cancel",
            container_name="cnt-cancel",
            test_dir=resolve_test_dir(server_dir, "test-cancel"),
            server_dir=server_dir,
            passed=False,
            cancelled=True,
            retention_hours=24.0,
        )
        assert plan_cancel.remove_container is True
        assert plan_cancel.purge_artifacts is False
        assert plan_cancel.reason == "cancelled_retention"

        plan_zero_ret = TestCleanupPlan.create(
            server_id="srv-1",
            test_id="test-fail",
            container_name="cnt-fail",
            test_dir=resolve_test_dir(server_dir, "test-fail"),
            server_dir=server_dir,
            passed=False,
            cancelled=False,
            retention_hours=0.0,
        )
        assert plan_zero_ret.purge_artifacts is True

    async def test_execute_cleanup_plan_success_and_docker_failure(self, tmp_path: Path) -> None:
        server_dir = tmp_path / "srv-1"
        test_dir = resolve_test_dir(server_dir, "t-1")
        test_dir.mkdir(parents=True, exist_ok=True)
        (test_dir / "server.properties").write_text("motd=test", encoding="utf-8")

        plan_ok = TestCleanupPlan(
            test_id="t-1",
            server_id="srv-1",
            test_dir=test_dir,
            container_name="c-1",
            remove_container=True,
            purge_artifacts=True,
            retention_hours=0.0,
            reason="passed_purge",
        )
        with patch("subprocess.run", return_value=MagicMock(returncode=0)):
            res_ok = await execute_cleanup_plan(plan_ok)
        assert res_ok.container_removed is True
        assert res_ok.artifacts_purged is True
        assert res_ok.error is None
        assert not test_dir.exists()

        fail_dir = tmp_path / "t-fail"
        fail_dir.mkdir()
        plan_err = TestCleanupPlan(
            test_id="t-fail",
            server_id="srv-1",
            test_dir=fail_dir,
            container_name="c-fail",
            remove_container=True,
            purge_artifacts=False,
            retention_hours=0.0,
            reason="failed_test",
        )
        with patch(
            "subprocess.run", return_value=MagicMock(returncode=1, stderr="no such container")
        ):
            res_err = await execute_cleanup_plan(plan_err)
        assert res_err.container_removed is False
        assert res_err.error is not None and "no such container" in res_err.error

    async def test_lazy_artifact_pruning_retains_fresh_and_purges_expired(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import UTC, datetime, timedelta

        srv_id = "srv-prune"
        servers_dir = tmp_path / "servers"
        servers_dir.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(servers_dir))

        fresh_dir = servers_dir / srv_id / ".onx" / "tests" / "tr-fresh"
        fresh_dir.mkdir(parents=True, exist_ok=True)
        (fresh_dir / "crash.log").write_text("fresh crash", encoding="utf-8")

        expired_dir = servers_dir / srv_id / ".onx" / "tests" / "tr-expired"
        expired_dir.mkdir(parents=True, exist_ok=True)
        (expired_dir / "crash.log").write_text("old crash", encoding="utf-8")

        now = datetime.now(UTC)
        await seed_server(
            srv_id,
            "PruneServer",
            str(servers_dir / srv_id),
            server_type="vanilla",
            status="STOPPED",
        )
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-fresh",
                    server_id=srv_id,
                    commit_id="c-fresh",
                    status=TestRunStatus.FAILED,
                    failure_reason="SERVER_CRASH",
                    created_at=now - timedelta(hours=1),
                    artifacts_purged=False,
                )
            )
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-expired",
                    server_id=srv_id,
                    commit_id="c-expired",
                    status=TestRunStatus.FAILED,
                    failure_reason="SERVER_CRASH",
                    created_at=now - timedelta(hours=30),
                    artifacts_purged=False,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            result = await PruneTestArtifactsHandler.execute_pruning(
                session=session, server_id=srv_id, retention_hours=24, now=now
            )
            await session.commit()

        assert result.success is True
        assert result.details["pruned_count"] == 1
        assert fresh_dir.exists()
        assert not expired_dir.exists()

        async with database.session_factory() as session:
            m_fresh = await session.get(ServerTestRunModel, "tr-fresh")
            m_expired = await session.get(ServerTestRunModel, "tr-expired")
            assert m_fresh is not None and m_fresh.artifacts_purged is False
            assert m_expired is not None and m_expired.artifacts_purged is True
            await reap_stale_reservations(session)

    async def test_reap_and_prune_skip_missing_server_or_null_root_path(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        from datetime import UTC, datetime, timedelta

        now = datetime.now(UTC)
        caplog.set_level(logging.WARNING)

        await seed_server(
            "srv-null-reap",
            "Null Root Reap",
            None,
            server_type="vanilla",
            port=25565,
            status="STOPPED",
        )
        await seed_server(
            "srv-null-prune",
            "Null Root Prune",
            None,
            server_type="vanilla",
            port=25566,
            status="STOPPED",
        )

        # 1. reap_stale_reservations skips missing server and NULL root_path
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-missing-srv",
                    server_id="srv-non-existent",
                    commit_id="c-1",
                    status=TestRunStatus.FAILED,
                    failure_reason="SERVER_CRASH",
                    created_at=now - timedelta(hours=30),
                    artifacts_purged=False,
                )
            )
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-null-root",
                    server_id="srv-null-reap",
                    commit_id="c-2",
                    status=TestRunStatus.FAILED,
                    failure_reason="SERVER_CRASH",
                    created_at=now - timedelta(hours=30),
                    artifacts_purged=False,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            await reap_stale_reservations(session, at=now, artifact_retention_hours=24)
            await session.commit()

        # 2. PruneTestArtifactsHandler.execute_pruning skips missing server and NULL root_path
        async with database.session_factory() as session:
            repo = SQLVersioningRepository(session)
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-prune-missing",
                    server_id="srv-prune-nonexistent",
                    commit_id="c-3",
                    status=TestRunStatus.FAILED,
                    failure_reason="SERVER_CRASH",
                    created_at=now - timedelta(hours=30),
                    artifacts_purged=False,
                )
            )
            await repo.save_test_run(
                ServerTestRun(
                    id="tr-prune-null",
                    server_id="srv-null-prune",
                    commit_id="c-4",
                    status=TestRunStatus.CANCELLED,
                    failure_reason="Discarded by user",
                    created_at=now - timedelta(hours=30),
                    artifacts_purged=False,
                )
            )
            await session.commit()

        async with database.session_factory() as session:
            prune_res = await PruneTestArtifactsHandler.execute_pruning(
                session=session, retention_hours=24, now=now
            )
            await session.commit()

        assert prune_res.success is True
        assert prune_res.details["pruned_count"] == 2

        warnings = [rec.message for rec in caplog.records if rec.levelno >= logging.WARNING]
        for expected in (
            "Skipping artifact cleanup for test tr-missing-srv: "
            "server srv-non-existent missing or root_path is NULL",
            "Skipping artifact cleanup for test tr-null-root: "
            "server srv-null-reap missing or root_path is NULL",
            "Skipping artifact cleanup for test tr-prune-missing: "
            "server srv-prune-nonexistent missing or root_path is NULL",
            "Skipping artifact cleanup for test tr-prune-null: "
            "server srv-null-prune missing or root_path is NULL",
        ):
            assert any(expected in msg for msg in warnings), expected

        async with database.session_factory() as session:
            for tid in ("tr-missing-srv", "tr-null-root", "tr-prune-missing", "tr-prune-null"):
                row = await session.get(ServerTestRunModel, tid)
                assert row is not None and row.artifacts_purged is True


# ==============================================================================
# 4. Non-Bot Assertion Rules, Crash Analysis & Evidence Bundle
# ==============================================================================


class TestAssertionRulesAndEvidenceBundle:
    def test_assertion_rules_config_validation_and_roundtrip(self) -> None:
        for bad_ratio in (1.5, -0.1):
            with pytest.raises(
                ValueError, match="min_connected_bots_ratio must be between 0.0 and 1.0"
            ):
                AssertionRulesConfig.from_dict({"min_connected_bots_ratio": bad_ratio})

        with pytest.raises(ValueError, match="max_disconnects cannot be negative"):
            AssertionRulesConfig.from_dict({"max_disconnects": -1})

        with pytest.raises(ValueError, match="min_boot_seconds cannot be negative"):
            AssertionRulesConfig.from_dict({"min_boot_seconds": -5.0})

        with pytest.raises(ValueError, match="cannot be less than min_boot_seconds"):
            AssertionRulesConfig.from_dict({"min_boot_seconds": 30.0, "max_boot_seconds": 10.0})

        valid_data = {
            "min_connected_bots_ratio": 0.8,
            "max_disconnects": 2,
            "min_boot_seconds": 5.0,
            "max_boot_seconds": 120.0,
            "disallow_crash_reports": True,
            "disallow_error_logs": True,
            "required_log_markers": ["Server marked as running!"],
            "forbidden_log_markers": ["NullPointerException"],
        }
        cfg = AssertionRulesConfig.from_dict(valid_data)
        assert cfg.min_connected_bots_ratio == 0.8
        assert cfg.max_disconnects == 2
        assert cfg.to_dict() == valid_data

    def test_evaluate_common_rules_markers_and_crash_culprit(self, tmp_path: Path) -> None:
        rules = AssertionRulesConfig(
            required_log_markers=["Done (1.234s)!"],
            forbidden_log_markers=["FATAL EXCEPTION"],
        )

        # Clean run
        items, fail_reason, _ = evaluate_common_rules(
            rules, "Starting server\nDone (1.234s)!\nReady.", tmp_path
        )
        assert fail_reason is None
        assert all(it.passed for it in items)

        # Missing required marker
        items, fail_reason, _ = evaluate_common_rules(
            rules, "Starting server\nReady without done marker.", tmp_path
        )
        assert fail_reason is not None and "was not found in server logs" in fail_reason
        assert not next(it for it in items if it.name.startswith("required_marker:")).passed

        # Forbidden marker present
        items, fail_reason, _ = evaluate_common_rules(
            rules, "Starting server\nFATAL EXCEPTION in thread\nDone (1.234s)!", tmp_path
        )
        assert fail_reason is not None and "was detected in server logs" in fail_reason
        assert not next(it for it in items if it.name.startswith("forbidden_marker:")).passed

        # Crash report with culprit mod
        crash_dir = tmp_path / "crash-reports"
        crash_dir.mkdir(parents=True, exist_ok=True)
        (crash_dir / "crash-2026-09-28_12.00.00-server.txt").write_text(
            "net.minecraftforge.fml.ModLoadingException: "
            "Mod ironchests encountered an error\n"
            "Caused by: java.lang.NullPointerException\n"
            "\tat com.example.ironchests.Init.load(Init.java:42)\n",
            encoding="utf-8",
        )
        _, fail_reason, crash_info = evaluate_common_rules(rules, "server log", tmp_path)
        assert fail_reason is not None and "Crash detected" in fail_reason
        assert crash_info["suspected_culprit_mods"]
        assert "ironchest" in crash_info["suspected_culprit_mods"][0].lower()

    async def test_smoke_test_verifier_no_bot_ratio_requirement(self, tmp_path: Path) -> None:
        verifier = SmokeTestVerifier()
        spec = MagicMock()
        spec.bot_config = BotVerificationConfig(duration_seconds=10.0)
        spec.minecraft_version = "1.20.4"
        handle = MagicMock()
        handle.test_dir = str(tmp_path)
        handle.container_name = "test-container"
        strategy = MagicMock()
        strategy.downgraded_from = None

        with patch(
            "app.modules.versioning.infrastructure.verifiers.SmokeTestRunner.run_smoke_test",
            new_callable=AsyncMock,
            return_value=MagicMock(passed=True, failure_reason=None, log_output="Booted"),
        ):
            verdict = await verifier.verify(
                spec=spec,
                handle=handle,
                rules=AssertionRulesConfig(),
                strategy=strategy,
                container_ip="127.0.0.1",
                rcon_password=None,
                on_log=lambda _msg: None,
            )
        assert verdict.passed is True
        assert not any("ratio" in item.name for item in verdict.assertions)

    def test_pattern_crash_analyzer_correlation(self) -> None:
        analyzer = PatternCrashAnalyzer()
        crash_content = (
            "---- Minecraft Crash Report ----\n"
            "Time: 2026-09-18 10:00:00\n"
            "Description: Exception in server tick loop\n"
            "net.minecraftforge.fml.ModLoadingException: Mod supermod encountered an error\n"
        )
        analysis = analyzer.analyze_crash_content(crash_content)
        assert analysis.blamed_mod == "supermod"
        assert analysis.failure_code.value == "MOD_CRASH"

        event = TestRunFailedEvent(
            server_id="srv-diag",
            test_id="tr-diag-1",
            commit_id="c-diag-1",
            failure_code="SERVER_CRASH",
            blamed_mod="supermod",
        )
        assert event.server_id == "srv-diag"
        assert event.blamed_mod == "supermod"

    def test_evidence_bundle_schema_dual_keys_and_log_cap(self) -> None:
        runner = DockerTestExecutionRunner()
        handle = MagicMock(
            test_id="test-ev-1",
            server_id="srv-ev",
            commit_id="commit-abcdef",
            container_name="onx-test-container",
            operation_id="op-12345",
        )
        verdict = AssertionVerdict(
            passed=True,
            failure_reason=None,
            assertions=[
                AssertionItem(name="container_started", passed=True),
                AssertionItem(name="boot_gate_passed", passed=True),
            ],
            extra_context={
                "crash_info": {
                    "blamed_mod": "mod_a.jar",
                    "suspected_culprit_mods": ["mod_a.jar"],
                    "summary": "Crash in mod_a",
                }
            },
        )
        bundle = runner._build_evidence_bundle(
            handle=handle,
            runtime_data={
                "runtime_id": "rt-123",
                "container_id": "cnt-456",
                "status": "STOPPED",
                "exit_code": 0,
                "oom_killed": False,
            },
            verdict=verdict,
            log_tail=[f"line {i}" for i in range(150)],
        )

        assert bundle["schema_version"] == "1.0"
        assert bundle["operation_id"] == "op-12345"
        assert bundle["test_id"] == "test-ev-1"
        assert bundle["assertions"]["boot_passed"] is True
        assert bundle["assertions"]["boot_gate_passed"] is True
        assert bundle["crash_analysis"]["blamed_mod"] == "mod_a.jar"
        assert "mod_a.jar" in bundle["crash_analysis"]["suspected_culprit_mods"]
        assert len(bundle["log_tail"]) <= 100
        assert bundle["log_tail"][-1] == "line 149"


# ==============================================================================
# 5. Isolated Test Runner Core Lifecycle (No Retired Bot-Driver Stubs)
# ==============================================================================


class TestIsolatedTestRunnerCore:
    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            (
                {"startup_command": ["bash", "run.sh", "nogui"]},
                ["bash", "/data/run.sh", "nogui"],
            ),
            (
                {"startup_command": ["cmd", "/c", "run.bat"]},
                ["bash", "/data/run.sh", "nogui"],
            ),
            (
                {"image": "itzg/minecraft-server:latest", "force_itzg_entrypoint": True},
                [],
            ),
            (
                {
                    "startup_jar": "paper-1.21.1-123.jar",
                    "image": "itzg/minecraft-server:latest",
                    "force_itzg_entrypoint": False,
                    "memory_min_mb": 1024,
                    "memory_max_mb": 2048,
                },
                ["java", "-Xms1024M", "-Xmx2048M", "-jar", "/data/paper-1.21.1-123.jar", "nogui"],
            ),
            (
                {
                    "startup_jar": "custom-server.jar",
                    "memory_min_mb": 2048,
                    "memory_max_mb": 4096,
                    "cpu_cores": 2,
                },
                [
                    "java",
                    "-Xms2048M",
                    "-Xmx4096M",
                    "-XX:ActiveProcessorCount=2",
                    "-jar",
                    "/data/custom-server.jar",
                    "nogui",
                ],
            ),
            (
                {"memory_min_mb": 1024, "memory_max_mb": 2048},
                ["java", "-Xms1024M", "-Xmx2048M", "-jar", "/data/server.jar", "nogui"],
            ),
            (
                {
                    "jvm_flags": ["-Dfml.readTimeout=180"],
                    "memory_min_mb": 1024,
                    "memory_max_mb": 2048,
                },
                [
                    "java",
                    "-Dfml.readTimeout=180",
                    "-Xms1024M",
                    "-Xmx2048M",
                    "-jar",
                    "/data/server.jar",
                    "nogui",
                ],
            ),
        ],
    )
    def test_build_docker_server_cmd_variants(
        self, kwargs: dict[str, Any], expected: list[str]
    ) -> None:
        assert build_docker_server_cmd(**kwargs) == expected

    def test_stage_file_reflink_or_copy_success_and_nonzero_fallback(self, tmp_path: Path) -> None:
        src = tmp_path / "source.jar"
        src.write_bytes(b"fake-jar-content")

        # 1. MSYS2 / nonzero cp falls back to shutil.copy2
        dst_fallback = tmp_path / "fallback" / "source.jar"
        failed_cp = MagicMock(returncode=1, stdout=b"", stderr=b"unsupported option")
        with patch("subprocess.run", return_value=failed_cp):
            stage_file_reflink_or_copy(src, dst_fallback)
        assert dst_fallback.read_bytes() == b"fake-jar-content"

        # 2. Successful cp --reflink=auto needs no fallback
        dst_ok = tmp_path / "ok" / "source.jar"
        dst_ok.parent.mkdir()

        def fake_cp(_cmd: list[str], **_kwargs: Any) -> MagicMock:
            shutil.copy2(str(src), str(dst_ok))
            return MagicMock(returncode=0, stdout=b"", stderr=b"")

        with patch("subprocess.run", side_effect=fake_cp) as mock_run:
            stage_file_reflink_or_copy(src, dst_ok)
        mock_run.assert_called_once()
        assert dst_ok.read_bytes() == b"fake-jar-content"

    def test_stage_configs_argfile_loader_without_bootstrap_fails_clearly(
        self, tmp_path: Path
    ) -> None:
        runner = DockerTestExecutionRunner()
        live = tmp_path / "live"
        live.mkdir()
        test_root = tmp_path / "test"
        test_root.mkdir()
        spec = TestSpec(
            test_id="t-missing-libs",
            server_id="srv-missing",
            commit=ServerCommit(
                id="c-miss",
                server_id="srv-missing",
                message="missing bootstrap",
                manifest=CommitManifest(server_type="quilt", minecraft_version="1.21.1"),
            ),
            server_dir=str(live),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )
        with pytest.raises(RuntimeError, match="unix_args.txt"):
            runner._stage_test_configs_and_executable(spec, test_root, spec.commit.manifest)

    async def test_run_test_stages_argfile_libraries_off_event_loop(self, tmp_path: Path) -> None:
        import threading

        from app.modules.versioning.infrastructure.bot_drivers import BotVerificationResult
        from app.modules.versioning.infrastructure.btrfs_zfs_driver import (
            BtrfsZfsSnapshotDriver,
        )

        srv_id = "srv-argfile-1"
        test_id = "tr-argfile-100"
        srv_dir = tmp_path / "server"
        args_rel = "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"
        args_path = srv_dir / args_rel
        args_path.parent.mkdir(parents=True)
        args_path.write_text("-cp libraries/forge.jar net.minecraftforge.Main\n", encoding="utf-8")
        (args_path.parent / "forge.jar").write_bytes(b"forge-runtime")
        (srv_dir / "user_jvm_args.txt").write_text("-Xmx2G\n", encoding="utf-8")
        (srv_dir / "aaa-other.jar").write_bytes(b"stray-jar")
        (srv_dir / "server.properties").write_text(
            "motd=Prod\nonline-mode=true\n", encoding="utf-8"
        )

        await seed_server(srv_id, "ArgfileServer", srv_dir, server_type="forge", status="STOPPED")
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_test_run(
                ServerTestRun(
                    id=test_id,
                    server_id=srv_id,
                    commit_id="c-argfile-1",
                    status=TestRunStatus.RUNNING,
                )
            )
            await session.commit()

        runner = DockerTestExecutionRunner(event_bus=EventBus())
        spec = TestSpec(
            test_id=test_id,
            server_id=srv_id,
            commit=ServerCommit(
                id="c-argfile-1",
                server_id=srv_id,
                message="argfile staging test",
                manifest=CommitManifest(
                    server_type="forge",
                    minecraft_version="1.20.1",
                    configs={"server.properties": "motd=Test\nonline-mode=true\n"},
                ),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        main_ident = threading.get_ident()
        clone_threads: list[int] = []

        def _clone_recorder(
            _src: object, _dst: object, *_args: object, **_kwargs: object
        ) -> None:
            clone_threads.append(threading.get_ident())

        captured_cmds: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            if isinstance(cmd, list):
                captured_cmds.append(cmd)
            return MagicMock(returncode=0, stdout="container-id\n", stderr="")

        async def _fake_verify(
            _spec: object,
            handle_: TestHandle,
            _deployment: object,
            strategy: object = None,
            rcon_password: object = None,
        ) -> None:
            _ = (strategy, rcon_password)
            handle_.set_result(
                BotVerificationResult(
                    passed=True, connected_bots=0, total_bots=0, disconnects=0, logs=["Done"]
                )
            )

        with (
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch.object(BtrfsZfsSnapshotDriver, "clone_world", _clone_recorder),
            patch("subprocess.run", side_effect=fake_run),
            patch.object(runner, "_execute_verification", _fake_verify),
        ):
            handle = await runner.run_test(spec)
            res = await handle.wait_for_completion()

        assert res.passed is True
        docker_runs = [c for c in captured_cmds if c[:2] == ["docker", "run"]]
        assert docker_runs
        run_cmd = docker_runs[0]
        assert f"@/data/{args_rel}" in run_cmd
        assert "@/data/user_jvm_args.txt" in run_cmd
        assert "-jar" not in run_cmd
        assert "/data/aaa-other.jar" not in run_cmd

        test_root = Path(handle.test_dir)
        assert (test_root / args_rel).read_text(encoding="utf-8").startswith("-cp libraries/")
        forge_jar = test_root / "libraries/net/minecraftforge/forge/1.20.1-47.2.0/forge.jar"
        assert forge_jar.read_bytes() == b"forge-runtime"
        assert (test_root / "user_jvm_args.txt").read_text(encoding="utf-8") == "-Xmx2G\n"
        assert not (test_root / "aaa-other.jar").exists()
        assert clone_threads and all(ident != main_ident for ident in clone_threads)

    async def test_docker_test_runner_smoke_pipeline_and_evidence_persistence(
        self, tmp_path: Path
    ) -> None:
        srv_id = "srv-ev-1"
        test_id = "tr-ev-100"
        srv_dir = tmp_path / "server"
        srv_dir.mkdir(parents=True, exist_ok=True)
        (srv_dir / "server.properties").write_text(
            "motd=ProdServer\nonline-mode=true\n", encoding="utf-8"
        )

        await seed_server(srv_id, "EvServer", srv_dir, server_type="vanilla", status="STOPPED")
        async with database.session_factory() as session:
            await SQLVersioningRepository(session).save_test_run(
                ServerTestRun(
                    id=test_id,
                    server_id=srv_id,
                    commit_id="c-ev-1",
                    status=TestRunStatus.RUNNING,
                )
            )
            await session.commit()

        runner = DockerTestExecutionRunner(event_bus=EventBus())
        spec = TestSpec(
            test_id=test_id,
            server_id=srv_id,
            commit=ServerCommit(
                id="c-ev-1",
                server_id=srv_id,
                message="smoke pipeline test",
                manifest=CommitManifest(
                    server_type="vanilla",
                    minecraft_version="1.21.1",
                    configs={"server.properties": "motd=TestServer\nonline-mode=true\n"},
                ),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        logs_dir = srv_dir / ".onx" / "tests" / test_id / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "latest.log").write_text(
            "[12:00:10] [Server thread/INFO]: Done (5.12s)! For help, type 'help'\n",
            encoding="utf-8",
        )

        def fake_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            cmd_str = " ".join(str(c) for c in cmd)
            if "inspect" in cmd_str and "State.Running" in cmd_str:
                return MagicMock(returncode=0, stdout="true\n", stderr="")
            if "inspect" in cmd_str and "State.ExitCode" in cmd_str:
                return MagicMock(returncode=0, stdout="0\n", stderr="")
            if "inspect" in cmd_str and "State.OOMKilled" in cmd_str:
                return MagicMock(returncode=0, stdout="false\n", stderr="")
            if "inspect" in cmd_str and "IPAddress" in cmd_str:
                return MagicMock(returncode=0, stdout="172.17.0.2\n", stderr="")
            return MagicMock(returncode=0, stdout="container-id\n", stderr="")

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", side_effect=fake_run),
            patch.object(runner, "cleanup_test", new=AsyncMock()),
        ):
            handle = await runner.run_test(spec)
            assert isinstance(handle, TestHandle)
            res = await handle.wait_for_completion()

        assert res.passed is True
        assert handle.status == TestRunStatus.PASSED
        assert handle.runtime_id is not None

        # Verify isolated server.properties forces online-mode=false
        test_props = Path(handle.test_dir) / "server.properties"
        assert "online-mode=false" in test_props.read_text(encoding="utf-8")

        # Verify persisted evidence bundle and terminated runtime row
        async with database.session_factory() as session:
            db_run = await session.get(ServerTestRunModel, test_id)
            assert db_run is not None
            assert db_run.runtime_id == handle.runtime_id
            assert db_run.evidence_bundle is not None
            bundle = db_run.evidence_bundle
            assert bundle["runtime"]["exit_code"] == 0
            assert bundle["runtime"]["container_name"] == handle.container_name
            assert bundle["assertions"]["clean_shutdown"] is True
            assert "log_tail" in bundle

            db_rt = await session.get(ServerRuntimeModel, handle.runtime_id)
            assert db_rt is not None and db_rt.status == "terminated"

    async def test_docker_test_runner_concurrent_runs_accepted(self, tmp_path: Path) -> None:
        runner = DockerTestExecutionRunner()
        assert not hasattr(runner, "_server_locks")

        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        commit = ServerCommit(
            id="c-123",
            server_id="srv-1",
            message="concurrent",
            manifest=CommitManifest(server_type="vanilla", minecraft_version="1.21.1"),
        )
        bot_cfg = BotVerificationConfig(bot_count=0, bot_tech=BotTech.AUTO)

        spec1 = TestSpec(
            test_id="t-1",
            server_id="srv-1",
            commit=commit,
            server_dir=str(srv_dir),
            bot_config=bot_cfg,
        )
        spec2 = TestSpec(
            test_id="t-2",
            server_id="srv-1",
            commit=commit,
            server_dir=str(srv_dir),
            bot_config=bot_cfg,
        )

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", return_value=MagicMock(returncode=0, stdout="id\n", stderr="")),
        ):
            handle1 = await runner.run_test(spec1)
            handle2 = await runner.run_test(spec2)

            assert handle1.test_id == "t-1"
            assert handle2.test_id == "t-2"
            assert handle1.container_name != handle2.container_name
            await handle1.wait_for_completion()
            await handle2.wait_for_completion()
            await runner.cleanup_test(handle1, passed=True)
            await runner.cleanup_test(handle2, passed=True)

    async def test_docker_test_runner_crash_report_blaming_integration(
        self, tmp_path: Path
    ) -> None:
        runner = DockerTestExecutionRunner()
        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        forge_args = srv_dir / "libraries/net/minecraftforge/forge/1.21.1-52.0.0/unix_args.txt"
        forge_args.parent.mkdir(parents=True)
        forge_args.write_text("-cp libraries/forge.jar net.minecraftforge.Main\n", encoding="utf-8")
        (srv_dir / "user_jvm_args.txt").write_text("-Xmx2G\n", encoding="utf-8")
        spec = TestSpec(
            test_id="t-crash99",
            server_id="srv-crash",
            commit=ServerCommit(
                id="c-crash",
                server_id="srv-crash",
                message="crash test",
                manifest=CommitManifest(server_type="forge", minecraft_version="1.21.1"),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        def fake_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            if "docker" in cmd and "run" in cmd:
                crash_dir = srv_dir / ".onx" / "tests" / "t-crash99" / "crash-reports"
                crash_dir.mkdir(parents=True, exist_ok=True)
                (crash_dir / "crash-2026-09-14.txt").write_text(
                    "net.minecraftforge.fml.ModLoadingException: "
                    "Mod ironchests encountered an error\n"
                    "Caused by: java.lang.NullPointerException\n"
                    "\tat com.example.ironchests.Init.load(Init.java:42)\n",
                    encoding="utf-8",
                )
            return MagicMock(returncode=0, stdout="id\n", stderr="")

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", side_effect=fake_run),
        ):
            handle = await runner.run_test(spec)
            res = await handle.wait_for_completion()
            assert res.passed is False
            assert handle.status == TestRunStatus.FAILED
            assert "ironchests" in str(res.failure_reason)
            await runner.cleanup_test(handle, passed=False)

    async def test_docker_runner_boot_gate_dead_container_never_passes(
        self, tmp_path: Path
    ) -> None:
        runner = DockerTestExecutionRunner()
        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text("online-mode=true\n", encoding="utf-8")

        spec = TestSpec(
            test_id="t-deadboot",
            server_id="srv-dead",
            commit=ServerCommit(
                id="c-dead",
                server_id="srv-dead",
                message="dead boot test",
                manifest=CommitManifest(
                    server_type="vanilla",
                    minecraft_version="1.21.1",
                    configs={"server.properties": "online-mode=true\n"},
                ),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        def dead_container_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            if isinstance(cmd, list) and "inspect" in cmd:
                return MagicMock(returncode=0, stdout="false\n", stderr="")
            return MagicMock(returncode=0, stdout="deadcontainerid\n", stderr="")

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", side_effect=dead_container_run),
        ):
            handle = await runner.run_test(spec)
            res = await handle.wait_for_completion()

        assert res.passed is False
        assert handle.status == TestRunStatus.FAILED
        assert res.failure_reason and len(res.failure_reason) > 0

    @pytest.mark.skipif(os.name != "posix", reason="POSIX-only UID mapping assertion")
    async def test_test_container_launch_hardening_and_user_uid_gid(self, tmp_path: Path) -> None:
        runner = DockerTestExecutionRunner()
        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text("online-mode=true\n", encoding="utf-8")

        spec = TestSpec(
            test_id="t-uidparity",
            server_id="srv-uid",
            commit=ServerCommit(
                id="c-uid",
                server_id="srv-uid",
                message="uid parity test",
                manifest=CommitManifest(
                    server_type="vanilla",
                    minecraft_version="1.21.1",
                    configs={"server.properties": "online-mode=true\n"},
                ),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        captured_cmds: list[list[str]] = []

        def capture_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            if isinstance(cmd, list):
                captured_cmds.append(cmd)
            if "inspect" in cmd:
                return MagicMock(returncode=0, stdout="false\n", stderr="")
            return MagicMock(returncode=0, stdout="uidparitycontainer\n", stderr="")

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", side_effect=capture_run),
        ):
            handle = await runner.run_test(spec)
            await handle.wait_for_completion()

        docker_runs = [c for c in captured_cmds if c[:2] == ["docker", "run"]]
        assert docker_runs
        run_cmd = docker_runs[0]
        expected_uid_gid = ":".join(str(v) for v in resolve_non_root_user())
        assert "--user" in run_cmd
        user_idx = run_cmd.index("--user")
        assert run_cmd[user_idx + 1] == expected_uid_gid
        assert expected_uid_gid != "0:0"
        assert "--cap-drop=ALL" in run_cmd
        assert "--security-opt=no-new-privileges:true" in run_cmd
        assert "--pids-limit=2048" in run_cmd

        image_candidates = [
            i
            for i, tok in enumerate(run_cmd)
            if "temurin" in tok or "eclipse" in tok or tok.startswith("itzg/")
        ]
        assert image_candidates
        image_idx = image_candidates[0]
        assert user_idx < image_idx
        if len(run_cmd) > image_idx + 1:
            assert run_cmd[image_idx + 1] in ("java", "bash")
        else:
            assert "itzg" in run_cmd[image_idx]

    async def test_verification_exception_still_removes_container(self, tmp_path: Path) -> None:
        runner = DockerTestExecutionRunner()
        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text("online-mode=true\n", encoding="utf-8")
        forge_args = srv_dir / "libraries/net/minecraftforge/forge/1.20.1-47.2.0/unix_args.txt"
        forge_args.parent.mkdir(parents=True)
        forge_args.write_text("-cp libraries/forge.jar net.minecraftforge.Main\n", encoding="utf-8")
        (srv_dir / "user_jvm_args.txt").write_text("-Xmx2G\n", encoding="utf-8")

        spec = TestSpec(
            test_id="t-cleanup",
            server_id="srv-cleanup",
            commit=ServerCommit(
                id="c-cleanup",
                server_id="srv-cleanup",
                message="cleanup test",
                manifest=CommitManifest(
                    server_type="forge",
                    minecraft_version="1.20.1",
                    configs={"server.properties": "online-mode=true\n"},
                ),
            ),
            server_dir=str(srv_dir),
            bot_config=BotVerificationConfig(
                bot_count=0, duration_minutes=1, bot_tech=BotTech.AUTO
            ),
        )

        logs_dir = srv_dir / ".onx" / "tests" / spec.test_id / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / "latest.log").write_text(
            "[12:00:10] [Server thread/INFO]: Done (5.12s)! For help, type 'help'\n",
            encoding="utf-8",
        )

        captured_cmds: list[list[str]] = []
        rm_seen = asyncio.Event()
        loop = asyncio.get_running_loop()

        def capture_run(cmd: list[str], **_kwargs: Any) -> MagicMock:
            if isinstance(cmd, list):
                captured_cmds.append(cmd)
                if cmd[:3] == ["docker", "rm", "-f"]:
                    loop.call_soon_threadsafe(rm_seen.set)
            if "inspect" in cmd:
                return MagicMock(returncode=0, stdout="true\n", stderr="")
            return MagicMock(returncode=0, stdout="cleanupcontainer\n", stderr="")

        async def boom(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("injected driver failure")

        with (
            patch.object(StorageCapabilityProbe, "assert_supports_reflink", return_value=None),
            patch.object(ResourcePreflightProbe, "assert_sufficient_resources", return_value=None),
            patch("subprocess.run", side_effect=capture_run),
            patch(
                "app.modules.versioning.infrastructure.verifiers.SmokeTestRunner.run_smoke_test",
                side_effect=boom,
            ),
        ):
            handle = await runner.run_test(spec)
            res = await handle.wait_for_completion()
            await asyncio.wait_for(rm_seen.wait(), timeout=5.0)

        assert res.passed is False
        assert "injected driver failure" in (res.failure_reason or "")
        assert any(
            c[:3] == ["docker", "rm", "-f"] and handle.container_name in c for c in captured_cmds
        )


# ==============================================================================
# 6. Sandbox Bug-3 Reproduction (Docker Identity Stamping & Healing)
# ==============================================================================


class TestBug3SandboxRepro:
    async def test_bug_3_repro_and_permanent_prevention(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "servers"
        data_dir.mkdir(parents=True, exist_ok=True)
        server_dir = data_dir / "sandbox-srv"

        create_handler = CreateServerHandler(EventBus())
        mock_docker = AsyncMock()
        mock_docker.ping.return_value = True

        async def fake_download(*_args: Any, **kwargs: Any) -> None:
            deployment = kwargs.get("deployment")
            if deployment is not None:
                srv_path = Path(deployment.root_path)
                srv_path.mkdir(parents=True, exist_ok=True)
                (srv_path / "server.jar").write_bytes(b"PK fake server jar")

        cmd = CreateServerCommand(
            name="sandbox-srv",
            server_type="paper",
            minecraft_version="26.2",
            provider="docker",
        )
        with (
            patch(
                "app.modules.server.infrastructure.providers.provider_factory.get",
                return_value=mock_docker,
            ),
            patch(
                "app.modules.server.application.services.jar_service.download_server_jar",
                side_effect=fake_download,
            ),
            patch(
                "app.modules.server.application.services.jar_service.resolve_server_dir",
                return_value=str(server_dir),
            ),
        ):
            res = await create_handler.handle(cmd)
        assert res.success is True, f"Server creation failed: {res.error}"
        server_id = res.data["server_id"]

        # Identity file authoritatively stamped on creation
        identity_path = server_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file
        assert identity_path.exists()
        initial_doc = json.loads(identity_path.read_text(encoding="utf-8"))
        assert initial_doc["server_id"] == server_id
        assert initial_doc["provider"] == "docker"

        mock_settings = MagicMock()
        mock_settings.servers_data_dir = str(data_dir)

        # Clean reconciliation preserves docker server
        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            with patch(
                "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
                return_value=mock_settings,
            ):
                recon1 = await FilesystemReconciliationService(repo=repo).reconcile()
            assert (
                recon1.total_imported,
                recon1.total_deleted,
                recon1.total_missing,
                recon1.total_errors,
            ) == (0, 0, 0, 0)
            servers = await repo.list()
            assert len(servers) == 1
            assert str(servers[0].id) == server_id
            assert servers[0].runtime.provider == "docker"

        # Delete identity file -> reconciliation must HEAL_IDENTITY, not re-import as local
        identity_path.unlink()
        assert not identity_path.exists()

        async with database.session_factory() as session:
            repo = SQLServerRepository(session)
            with patch(
                "app.modules.server.application.services.filesystem_reconciliation.AppSettings",
                return_value=mock_settings,
            ):
                recon2 = await FilesystemReconciliationService(repo=repo).reconcile()
            assert recon2.total_healed == 1
            assert (recon2.total_imported, recon2.total_missing, recon2.total_deleted) == (0, 0, 0)

            assert identity_path.exists()
            restored_doc = json.loads(identity_path.read_text(encoding="utf-8"))
            assert restored_doc["server_id"] == server_id
            assert restored_doc["provider"] == "docker"

            servers_post = await repo.list()
            assert len(servers_post) == 1
            assert str(servers_post[0].id) == server_id
            assert servers_post[0].runtime.provider == "docker"


# ==============================================================================
# 7. Branch Runs, Data Templates, Port Sets, Console & Activity API
# ==============================================================================

_P43_SERVER_ID = "srv-p43"
_P43_OTHER_SERVER_ID = "srv-p43-other"
_P43_VERSIONING = f"/api/v1/servers/{_P43_SERVER_ID}/versioning"
_P43_ACTIVITY = f"/api/v1/servers/{_P43_SERVER_ID}/activity"


class _FakeDockerRunner:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.running = True
        self.logs = "line-one\nline-two"

    async def __call__(self, args: list[str]) -> tuple[int, str]:
        self.calls.append(list(args))
        if not args:
            return 0, ""
        if args[0] == "inspect":
            if "-f" in args:
                return 0, "true" if self.running else "false"
            return 0, json.dumps([{"State": {"ExitCode": 0, "OOMKilled": False}}])
        if args[0] == "logs":
            return 0, self.logs
        if args[0] == "create":
            return 0, "container-id-p43"
        return 0, ""


class _FakeRconClient:
    sent: list[tuple[str, str, int, str]] = []

    def __init__(self, host: str, port: int, password: str) -> None:
        self.host = host
        self.port = port
        self.password = password

    async def connect(self) -> None:
        type(self).sent.append(("connect", self.host, self.port, self.password))

    async def close(self) -> None:
        pass

    async def send_command(self, command: str) -> str:
        type(self).sent.append(("command", command, self.port, self.password))
        if command == "save-all flush":
            return "Saved the game"
        return f"result:{command}"


class _RefusingRconClient(_FakeRconClient):
    async def connect(self) -> None:
        raise ConnectionError("rcon unavailable (password=super-secret)")


def _p43_empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


async def _p43_seed_server(
    server_id: str,
    root: Path,
    *,
    mode: str = "advanced",
    provider: str = "docker",
    status: str = "STOPPED",
) -> None:
    async with database.session_factory() as session:
        session.add(
            ServerModel(
                id=server_id,
                name=server_id,
                server_type="paper",
                minecraft_version="1.20.4",
                status=status,
                root_path=str(root),
                working_directory=".",
                startup_jar="server.jar",
                deployment_host="127.0.0.1",
                port=29965 if server_id == _P43_SERVER_ID else 29966,
                java_args="-Xmx1G",
                memory_max_mb=4096,
                cpu_cores=2,
                mode=mode,
                provider=provider,
                max_concurrent_branch_runs=3,
                external_id=f"onx-{server_id}",
            )
        )
        await session.commit()


def _p43_write_server_tree(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text(
        "motd=P43\nrcon.password=super-secret\nrcon.port=25600\n", encoding="utf-8"
    )
    (root / "server.jar").write_bytes(b"jar")
    (root / "world").mkdir(exist_ok=True)
    (root / "world" / "level.dat").write_bytes(b"level-data")
    (root / "ops.json").write_text("[]", encoding="utf-8")


def _p43_init_repo(server_id: str, root: Path) -> None:
    layout = ensure_host_state_layout()
    lockfile = _p43_empty_lockfile()
    GitRepositoryService(layout).initialize(server_id, root, lockfile)
    LockfileService(layout).write(server_id, lockfile)


async def _p43_create_branch(server_id: str, name: str) -> None:
    await CreateBranchHandler().handle(CreateBranchCommand(server_id=server_id, name=name))


@pytest.fixture
async def p43_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    import psutil

    from app.api.v1.routers import versioning as versioning_router

    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    monkeypatch.setenv("ONX_MASTER_KEK", "11" * 32)
    (tmp_path / "servers").mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(
        psutil,
        "virtual_memory",
        lambda: SimpleNamespace(available=64 * 1024 * 1024 * 1024),
    )
    monkeypatch.setattr(os, "cpu_count", lambda: 32)
    _FakeRconClient.sent.clear()

    await seed_system_state(initialized=True, access_mode="LOCAL")
    await seed_user("u-p43-member", "p43member", role="member", all_servers_access=False)

    root = tmp_path / "servers" / _P43_SERVER_ID
    _p43_write_server_tree(root)
    await _p43_seed_server(_P43_SERVER_ID, root)
    _p43_init_repo(_P43_SERVER_ID, root)
    await _p43_create_branch(_P43_SERVER_ID, "feat-a")
    await _p43_create_branch(_P43_SERVER_ID, "feat-b")

    header = await seed_admin_header("u-p43-admin")
    runner = _FakeDockerRunner()
    layout = ensure_host_state_layout()
    service = BranchRuntimeService(
        layout,
        session_factory=database.session_factory,
        engine=database._engine,
        docker_runner=runner,
        rcon_client_factory=_FakeRconClient,
    )

    app, _, _, _ = build_test_app()
    app.dependency_overrides[versioning_router.get_branch_runtime_service] = lambda: service

    async with open_test_client(app) as client:
        yield SimpleNamespace(
            client=client,
            root=root,
            header=header,
            member_user_id="u-p43-member",
            runner=runner,
            service=service,
            layout=layout,
        )


async def _p43_start(api: Any, branch: str = "feat-a", **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"check_os_ports": False, **overrides}
    res = await api.client.post(
        f"{_P43_VERSIONING}/branches/{branch}/run", json=body, headers=api.header
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _p43_stop(api: Any, branch: str = "feat-a", **overrides: Any) -> dict[str, Any]:
    res = await api.client.post(
        f"{_P43_VERSIONING}/branches/{branch}/stop", json=dict(overrides), headers=api.header
    )
    assert res.status_code == 200, res.text
    return res.json()


@pytest.mark.skipif(os.name != "posix", reason="P4-3 Advanced-mode routes require a POSIX host")
class TestBranchRunsAndActivityAPI:
    async def test_data_template_crud_and_live_clone(self, p43_api: Any) -> None:
        api = p43_api
        res = await api.client.get(f"{_P43_VERSIONING}/data-templates", headers=api.header)
        assert res.status_code == 200 and res.json() == []

        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-live", "description": "live clone"},
            headers=api.header,
        )
        assert res.status_code == 201, res.text
        payload = res.json()
        assert payload["status"] == "ready"
        assert payload["operation_id"]
        template_id = payload["id"]
        template_root = api.layout.data_templates_dir(_P43_SERVER_ID) / template_id
        assert (template_root / ".onx-complete.json").is_file()
        assert (template_root / "world" / "level.dat").is_file()

        async with database.session_factory() as session:
            op = await session.get(OperationModel, payload["operation_id"])
            assert op is not None and op.status == "COMPLETED"

        res = await api.client.get(f"{_P43_VERSIONING}/data-templates", headers=api.header)
        assert res.status_code == 200
        assert [item["id"] for item in res.json()] == [template_id]

        # Async mode returns 202 and completes in background
        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-async", "async_mode": True},
            headers=api.header,
        )
        assert res.status_code == 202, res.text
        assert res.json()["status"] == "cloning"
        async_id = res.json()["id"]
        async_op_id = res.json()["operation_id"]

        async_op = None
        for _ in range(200):
            async with database.session_factory() as session:
                async_op = await session.get(OperationModel, async_op_id)
            if async_op is not None and async_op.status in ("COMPLETED", "FAILED"):
                break
            await asyncio.sleep(0.01)
        assert async_op is not None and async_op.status == "COMPLETED"
        async with database.session_factory() as session:
            row = await session.get(ServerDataTemplateModel, async_id)
            assert row is not None and row.status == "ready"

        # Duplicate name -> 409
        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-live"},
            headers=api.header,
        )
        assert res.status_code == 409, res.text

    async def test_running_rcon_refusal_marks_template_and_operation_failed(
        self, p43_api: Any
    ) -> None:
        api = p43_api
        api.runner.running = True
        api.service.rcon_client_factory = _RefusingRconClient
        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-refused"},
            headers=api.header,
        )
        assert res.status_code == 409, res.text
        assert res.json()["code"] == "HOT_CLONE_REFUSED"

        async with database.session_factory() as session:
            row = (
                (
                    await session.execute(
                        select(ServerDataTemplateModel).where(
                            ServerDataTemplateModel.name == "tmpl-refused"
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None and row.status == "failed"
            op = await session.get(OperationModel, row.operation_id)
            assert op is not None and op.status == "FAILED"

    async def test_delete_data_template_guards_and_cross_server_404(self, p43_api: Any) -> None:
        api = p43_api
        other_root = api.root.parent / _P43_OTHER_SERVER_ID
        other_root.mkdir(parents=True, exist_ok=True)
        await _p43_seed_server(_P43_OTHER_SERVER_ID, other_root)

        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-delete"},
            headers=api.header,
        )
        assert res.status_code == 201, res.text
        template_id = res.json()["id"]
        template_root = api.layout.data_templates_dir(_P43_SERVER_ID) / template_id

        # Active runtime mount -> 409
        async with database.session_factory() as session:
            session.add(
                ServerRuntimeModel(
                    id="rt-mounted",
                    server_id=_P43_SERVER_ID,
                    commit_id="commit-mounted",
                    status="running",
                    branch_name="feat-a",
                    data_template_id=template_id,
                )
            )
            await session.commit()
        res = await api.client.delete(
            f"{_P43_VERSIONING}/data-templates/{template_id}", headers=api.header
        )
        assert res.status_code == 409 and res.json()["code"] == "CONFLICT"

        async with database.session_factory() as session:
            rt = await session.get(ServerRuntimeModel, "rt-mounted")
            assert rt is not None
            rt.status = "terminated"
            await session.commit()

        # Cross-server delete -> 404
        res = await api.client.delete(
            f"/api/v1/servers/{_P43_OTHER_SERVER_ID}/versioning/data-templates/{template_id}",
            headers=api.header,
        )
        assert res.status_code == 404

        res = await api.client.delete(
            f"{_P43_VERSIONING}/data-templates/{template_id}", headers=api.header
        )
        assert res.status_code == 200
        assert not template_root.exists()
        async with database.session_factory() as session:
            assert await session.get(ServerDataTemplateModel, template_id) is None

    async def test_port_set_allocate_and_put(self, p43_api: Any) -> None:
        api = p43_api
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/port-set/allocate",
            json={
                "include_query": True,
                "plugin_port_names": ["geyser"],
                "check_os_ports": False,
            },
            headers=api.header,
        )
        assert res.status_code == 200, res.text
        allocated = res.json()["port_set"]
        assert allocated["game_port"] != allocated["rcon_port"]
        assert allocated["query_port"]
        assert allocated["plugin_ports"]["geyser"]

        async with database.session_factory() as session:
            row = (
                (
                    await session.execute(
                        select(ServerBranchModel).where(
                            ServerBranchModel.server_id == _P43_SERVER_ID,
                            ServerBranchModel.name == "feat-a",
                        )
                    )
                )
                .scalars()
                .first()
            )
            assert row is not None and row.port_set_json["game_port"] == allocated["game_port"]

        # Conflicting ports on another branch -> 409
        res = await api.client.put(
            f"{_P43_VERSIONING}/branches/feat-b/port-set",
            json={
                "game_port": allocated["game_port"],
                "rcon_port": allocated["rcon_port"],
                "check_os_ports": False,
            },
            headers=api.header,
        )
        assert res.status_code == 409 and res.json()["code"] == "DUPLICATE_PORT_SET"

        # main branch -> 422
        res = await api.client.put(
            f"{_P43_VERSIONING}/branches/main/port-set",
            json={"game_port": 25700, "rcon_port": 25701},
            headers=api.header,
        )
        assert res.status_code == 422

        # Explicit unique assignment -> 200
        res = await api.client.put(
            f"{_P43_VERSIONING}/branches/feat-b/port-set",
            json={
                "game_port": 25800,
                "rcon_port": 25801,
                "query_port": 25802,
                "plugin_ports": {"voice": 25803},
                "check_os_ports": False,
            },
            headers=api.header,
        )
        assert res.status_code == 200 and res.json()["port_set"]["game_port"] == 25800

        # Active runtime refuses re-allocation -> 409 BRANCH_RUNTIME_ACTIVE
        await _p43_start(api)
        res = await api.client.put(
            f"{_P43_VERSIONING}/branches/feat-a/port-set",
            json={"game_port": 25900, "rcon_port": 25901, "check_os_ports": False},
            headers=api.header,
        )
        assert res.status_code == 409 and res.json()["code"] == "BRANCH_RUNTIME_ACTIVE"
        await _p43_stop(api)

    async def test_branch_run_status_save_stop_and_uncommitted_warning(self, p43_api: Any) -> None:
        api = p43_api
        started = await _p43_start(api)
        assert started["commit_sha"] and started["runtime_id"]
        assert started["port_set"]["game_port"] >= 1024
        assert started["uncommitted_changes_warning"] is False
        runtime_id = started["runtime_id"]

        res = await api.client.get(f"{_P43_VERSIONING}/branches/feat-a/runtime", headers=api.header)
        assert res.status_code == 200, res.text
        status = res.json()
        assert status["runtime_status"] == "starting"
        assert status["runtime_id"] == runtime_id
        assert status["active_commit_sha"] == started["commit_sha"]
        assert status["port_set"]["rcon_port"] == started["port_set"]["rcon_port"]
        assert status["container_liveness"] is True
        assert status["worktree_locked"] is True
        assert status["worktree_lock_reason"] == f"runtime:{runtime_id}"

        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/save-data-template",
            json={"name": "tmpl-branch", "description": "from run"},
            headers=api.header,
        )
        assert res.status_code == 201 and res.json()["source_branch_name"] == "feat-a"

        stopped = await _p43_stop(api, save_template_name="tmpl-on-stop", keep_port_assignment=True)
        assert stopped["status"] == "stopped"
        assert stopped["saved_template_id"]
        assert stopped["saved_template_name"] == "tmpl-on-stop"

        res = await api.client.get(f"{_P43_VERSIONING}/branches/feat-a/runtime", headers=api.header)
        assert res.status_code == 200
        assert res.json()["runtime_status"] == "stopped"
        assert res.json()["worktree_locked"] is False
        assert res.json()["port_set"] is not None

        worktree = api.root / ".onx" / "worktrees" / "feat-a"
        (worktree / "dirty-file.txt").write_text("uncommitted", encoding="utf-8")
        dirty = await _p43_start(api)
        assert dirty["uncommitted_changes_warning"] is True
        await _p43_stop(api)

    async def test_branch_console_and_loopback_rcon(self, p43_api: Any) -> None:
        api = p43_api
        started = await _p43_start(api)
        rcon_port = started["port_set"]["rcon_port"]

        api.runner.logs = "boot-line\nready-line"
        res = await api.client.get(
            f"{_P43_VERSIONING}/branches/feat-a/console?tail=50", headers=api.header
        )
        assert res.status_code == 200
        assert res.json()["lines"] == ["boot-line", "ready-line"]
        assert any(
            call[:2] == ["logs", "--tail"] and call[-2:] == ["50", res.json()["container_name"]]
            for call in api.runner.calls
        )

        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/console/command",
            json={"command": "list"},
            headers=api.header,
        )
        assert res.status_code == 200 and res.json()["output"] == "result:list"
        assert any(
            entry[0] == "command" and entry[1] == "list" and entry[2] == rcon_port
            for entry in _FakeRconClient.sent
        )
        assert all(
            entry[1] == "127.0.0.1" for entry in _FakeRconClient.sent if entry[0] == "connect"
        )

        # Multiline injection rejected
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/console/command",
            json={"command": "say hi\nop someone"},
            headers=api.header,
        )
        assert res.status_code == 422

        # RCON failures must not leak password
        class _LeakyFailure(_FakeRconClient):
            async def send_command(self, _command: str) -> str:
                raise RuntimeError("boom super-secret")

        api.service.rcon_client_factory = _LeakyFailure
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/console/command",
            json={"command": "list"},
            headers=api.header,
        )
        assert res.status_code == 503
        assert "super-secret" not in res.text

        class _LostReply(_FakeRconClient):
            async def send_command(self, command: str) -> str:
                await super().send_command(command)
                raise RCONDeliveryUnknownError("private transport detail")

        api.service.rcon_client_factory = _LostReply
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/console/command",
            json={"command": "say hello"},
            headers=api.header,
        )
        assert res.status_code == 503
        assert res.json()["retryable"] is False
        assert res.json()["details"]["delivery"] == "unknown"
        assert "may have executed" in res.json()["message"]
        assert "private transport detail" not in res.text
        assert sum(entry[:2] == ("command", "say hello") for entry in _LostReply.sent) == 1
        api.service.rcon_client_factory = _FakeRconClient

        await _p43_stop(api)
        # Stopped provisioned branch still serves historical console logs; RCON requires running
        res = await api.client.get(f"{_P43_VERSIONING}/branches/feat-a/console", headers=api.header)
        assert res.status_code == 200
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/console/command",
            json={"command": "list"},
            headers=api.header,
        )
        assert res.status_code == 404

        # After destroy, both console and RCON return 404
        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/destroy", json={}, headers=api.header
        )
        assert res.status_code == 200
        assert res.json()["container_provisioned"] is False
        assert res.json()["released_ports"] is True
        assert (
            await api.client.get(f"{_P43_VERSIONING}/branches/feat-a/console", headers=api.header)
        ).status_code == 404
        assert (
            await api.client.post(
                f"{_P43_VERSIONING}/branches/feat-a/console/command",
                json={"command": "list"},
                headers=api.header,
            )
        ).status_code == 404

    async def test_branch_scoped_activity_filtering(self, p43_api: Any) -> None:
        api = p43_api
        for branch in ("feat-a", "feat-b"):
            await _p43_start(api, branch)
            res = await api.client.post(
                f"{_P43_VERSIONING}/branches/{branch}/save-data-template",
                json={"name": f"tmpl-{branch}"},
                headers=api.header,
            )
            assert res.status_code == 201, res.text
            await _p43_stop(api, branch)

        res = await api.client.get(f"{_P43_ACTIVITY}?branch=feat-a&limit=200", headers=api.header)
        assert res.status_code == 200
        items = res.json()["items"]
        assert items and all(item["branch_name"] == "feat-a" for item in items)
        event_types = {item["event_type"] for item in items}
        assert {
            "versioning.branch_started",
            "versioning.data_template_saved",
            "versioning.branch_stopped",
        } <= event_types

        res = await api.client.get(f"{_P43_ACTIVITY}?limit=200", headers=api.header)
        assert res.status_code == 200
        assert {item["branch_name"] for item in res.json()["items"]} >= {"feat-a", "feat-b"}

    async def test_rbac_read_vs_mutate(self, p43_api: Any) -> None:
        api = p43_api
        await seed_membership("mem-p43-rbac", _P43_SERVER_ID, api.member_user_id, "server_admin")
        viewer = await seed_api_key(api.member_user_id, ["server:version:read"])

        for path in ("/data-templates", "/branches/feat-a/runtime", "/branches/feat-a/console"):
            res = await api.client.get(f"{_P43_VERSIONING}{path}", headers=viewer)
            assert res.status_code != 403, (path, res.text)

        mutations = [
            ("POST", "/data-templates", {"name": "rbac"}),
            ("DELETE", "/data-templates/missing", None),
            ("POST", "/branches/feat-a/port-set/allocate", {}),
            ("PUT", "/branches/feat-a/port-set", {"game_port": 26000, "rcon_port": 26001}),
            ("POST", "/branches/feat-a/run", {}),
            ("POST", "/branches/feat-a/stop", {}),
            ("POST", "/branches/feat-a/save-data-template", {"name": "rbac"}),
            ("POST", "/branches/feat-a/console/command", {"command": "list"}),
        ]
        for method, path, body in mutations:
            res = await api.client.request(
                method, f"{_P43_VERSIONING}{path}", json=body, headers=viewer
            )
            assert res.status_code == 403, (method, path, res.text)

    async def test_m4_data_template_ownership_and_containment(self, p43_api: Any) -> None:
        api = p43_api
        other_root = api.root.parent / _P43_OTHER_SERVER_ID
        _p43_write_server_tree(other_root)
        await _p43_seed_server(_P43_OTHER_SERVER_ID, other_root)
        _p43_init_repo(_P43_OTHER_SERVER_ID, other_root)
        await _p43_create_branch(_P43_OTHER_SERVER_ID, "feat-a")

        res = await api.client.post(
            f"{_P43_VERSIONING}/data-templates",
            json={"name": "tmpl-owned"},
            headers=api.header,
        )
        assert res.status_code == 201
        foreign_id = res.json()["id"]

        res = await api.client.post(
            f"/api/v1/servers/{_P43_OTHER_SERVER_ID}/versioning/branches/feat-a/run",
            json={"data_template_id": foreign_id, "check_os_ports": False},
            headers=api.header,
        )
        assert res.status_code == 404

        outside = api.root.parent / "outside-template"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / ".onx-complete.json").write_text("{}", encoding="utf-8")
        bad_id = uuid.uuid4().hex
        async with database.session_factory() as session:
            session.add(
                ServerDataTemplateModel(
                    id=bad_id,
                    server_id=_P43_OTHER_SERVER_ID,
                    name="tmpl-outside",
                    storage_path=str(outside),
                    status="ready",
                )
            )
            await session.commit()
        res = await api.client.post(
            f"/api/v1/servers/{_P43_OTHER_SERVER_ID}/versioning/branches/feat-a/run",
            json={"data_template_id": bad_id, "check_os_ports": False},
            headers=api.header,
        )
        assert res.status_code == 422

    async def test_l4_runtime_ownership_on_stop(self, p43_api: Any) -> None:
        api = p43_api
        a = await _p43_start(api, "feat-a")
        b = await _p43_start(api, "feat-b")

        res = await api.client.post(
            f"{_P43_VERSIONING}/branches/feat-a/stop",
            json={"runtime_id": b["runtime_id"]},
            headers=api.header,
        )
        assert res.status_code == 404
        async with database.session_factory() as session:
            runtime = await session.get(ServerRuntimeModel, b["runtime_id"])
            assert runtime is not None and runtime.status == "starting"

        await _p43_stop(api, "feat-b", runtime_id=b["runtime_id"])
        await _p43_stop(api, "feat-a", runtime_id=a["runtime_id"])

    async def test_m1_service_mode_guard_fails_closed(self, p43_api: Any) -> None:
        api = p43_api
        await _p43_seed_server(_P43_OTHER_SERVER_ID, api.root, mode="simple")
        request = BranchStartRequest(
            server_id=_P43_OTHER_SERVER_ID,
            server_root=api.root,
            branch_name="feat-a",
            server_mode="advanced",
            server_provider="docker",
            check_os_ports=False,
        )
        with pytest.raises(ServerModeVersioningDisabledError):
            await api.service.start_branch_runtime(request)

    async def test_l1_cancelled_export_joins_worker_and_cleans_export_root(
        self, p43_api: Any
    ) -> None:
        api = p43_api
        started = threading.Event()
        release = threading.Event()
        finished = threading.Event()

        class _SlowExport:
            def assert_no_unresolved_secrets(self, *_args: Any, **_kwargs: Any) -> None:
                return None

            def export(self, request: Any, **_kwargs: Any) -> Any:
                destination = Path(request.destination)
                destination.mkdir(parents=True, exist_ok=True)
                (destination / "secret.txt").write_text("very-secret", encoding="utf-8")
                started.set()
                release.wait(timeout=5.0)
                finished.set()
                return SimpleNamespace(export_id=request.export_id)

        api.service.clean_export_service = _SlowExport()
        task = asyncio.create_task(
            api.service.start_branch_runtime(
                BranchStartRequest(
                    server_id=_P43_SERVER_ID,
                    server_root=api.root,
                    branch_name="feat-a",
                    server_mode="advanced",
                    server_provider="docker",
                    check_os_ports=False,
                )
            )
        )
        assert await asyncio.to_thread(started.wait, 5.0)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert finished.is_set(), "worker thread was not joined before cancellation returned"
        exports_root = api.root / ".onx" / "branch-exports"
        assert not exports_root.exists() or list(exports_root.iterdir()) == []
