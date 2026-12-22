"""Consolidated Docker provider, DooD path, network/RCON isolation, container hardening,
and local-to-Docker migration tests.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import inspect
import json
import os
import posixpath
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from pydantic import ValidationError as PydanticValidationError

from app.api.v1.schemas.import_server import ImportServerRequest
from app.api.v1.schemas.server import CommandRequest, ServerCreateRequest
from app.core.config import AppSettings
from app.core.container_hardening import (
    CAP_DROP_ALL,
    FALLBACK_GID,
    FALLBACK_UID,
    INTERNAL_TEST_NETWORK,
    NO_NEW_PRIVILEGES,
    OWNERSHIP_HELPER_PIDS_LIMIT,
    PIDS_LIMIT,
    ContainerHardeningError,
    data_mount_args,
    ensure_internal_network,
    hardening_args,
    ownership_helper_args,
    prepare_data_ownership,
    resolve_non_root_user,
    validate_data_only_mounts,
    validate_docker_image,
    validate_network_mode,
)
from app.core.event_bus import EventBus
from app.core.exceptions import (
    InvalidValueError,
    MCSError,
    NotFoundError,
    PathContainmentError,
    ProviderError,
    ValidationError,
)
from app.core.host_state import resolve_host_state_layout
from app.core.identity import IDENTITY
from app.core.persistence.db import database
from app.modules.exposure.domain.aggregate import DENY_LIST_PORTS, ServerExposure
from app.modules.exposure.domain.value_objects import ExposureMethod
from app.modules.server.application.commands.create_server import (
    CreateServerCommand,
    CreateServerHandler,
)
from app.modules.server.application.commands.import_server import (
    ImportServerCommand,
    ImportServerHandler,
)
from app.modules.server.application.services.docker_migration import (
    LEGACY_LOCAL_PROVIDERS,
    migrate_all_local_servers_to_docker,
    migrate_server_to_docker,
)
from app.modules.server.domain.diagnostics import FailureCode
from app.modules.server.domain.value_objects import (
    LaunchConfiguration,
    LocationType,
    ServerDeployment,
    default_provider_for_platform,
)
from app.modules.server.infrastructure.installer import ContainerInstallerRunner
from app.modules.server.infrastructure.models import ServerModel
from app.modules.server.infrastructure.providers.base import (
    ProviderFactory,
    ServerHandle,
    ServerProvider,
    ServerRuntimeStatus,
    get_dynamic_local_ip,
    provider_factory,
)
from app.modules.server.infrastructure.providers.docker import (
    DockerProvider,
    _compute_config_fingerprint,
    _compute_jvm_args_digest,
    _extract_container_ip_from_inspect,
    _inspect_hardening_compliance,
    build_docker_server_cmd,
    normalize_host_path,
    resolve_docker_image,
    resolve_docker_network,
    resolve_dood_rcon_endpoint,
    resolve_host_mount_path,
)
from app.modules.versioning.infrastructure.branch_runtime_service import (
    build_branch_docker_create_args,
)

_SKIP_POSIX_ONLY = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX UID/GID and chown root helper tests are Linux-only",
)


def _make_docker_command_fake(pid_ip: str = "1234\n"):
    async def _fake(*args: object, **_kwargs: object) -> tuple[int, str]:
        if not args:
            return (0, "")
        cmd = args[0]
        if cmd == "inspect":
            if "--format" in args and "{{json .}}" in args:
                return (1, "")
            return (0, pid_ip)
        return (0, "")

    return _fake


def _get_create_args(mock_docker: AsyncMock) -> list[str]:
    return list(next(c[0] for c in mock_docker.call_args_list if c[0] and c[0][0] == "create"))


def _fast_sleep() -> contextlib.AbstractContextManager[Any]:
    return patch("asyncio.sleep", AsyncMock(return_value=None))


# ── DockerProvider start, stop, console, RCON, diagnostics, and images ───────


class TestDockerProviderContract:
    async def test_docker_ping_success_windows_and_daemon_failures(self) -> None:
        provider = DockerProvider()
        for ret, side_eff, expected_ok, substr in [
            ((0, "linux\n"), None, True, "ok"),
            ((0, "windows\n"), None, False, "Switch to Linux containers"),
            ((1, "error during connect"), None, False, "Docker daemon is unreachable"),
            (None, FileNotFoundError("docker not found"), False, "docker not found"),
        ]:
            with patch.object(provider, "_docker_command", AsyncMock()) as mock_cmd:
                if side_eff is not None:
                    mock_cmd.side_effect = side_eff
                else:
                    mock_cmd.return_value = ret
                ok, msg = await provider.ping_detailed()
                assert ok is expected_ok
                assert substr in msg
                assert await provider.ping() is expected_ok

    async def test_docker_start_jar_cpu_affinity_and_hardening_flags(self, tmp_path: Path) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-paper"
        srv_dir.mkdir(parents=True)
        deployment = ServerDeployment(
            location_type=LocationType.DOCKER,
            root_path=str(srv_dir),
            startup_jar="paper-1.20.4.jar",
        )
        launch_config = LaunchConfiguration(
            java_executable="java",
            startup_jar="paper-1.20.4.jar",
            jvm_flags=("-Dfile.encoding=UTF-8", "-XX:+UseG1GC"),
            environment={"CUSTOM_ENV": "123"},
        )
        config: dict[str, Any] = {
            "image": "eclipse-temurin:21-jre-jammy",
            "port": 25565,
            "container_port": 25565,
            "memory_min_mb": 2048,
            "memory_max_mb": 4096,
            "cpu_cores": 2,
            "cpu_affinity": "0,1",
        }
        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()) as mock_ensure,
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
        ):
            mock_docker.side_effect = [
                (1, "No such container"),
                (0, ""),
                (0, ""),
                (0, "4567\n"),
                (0, "2026-01-01T00:00:00Z\n"),
            ]
            result = await provider.start(
                server_id="paper-srv",
                config=config,
                deployment=deployment,
                launch_config=launch_config,
            )

        assert result.status == ServerRuntimeStatus.RUNNING and result.pid == 4567
        assert result.metadata["server_dir"] == normalize_host_path(srv_dir)
        mock_ensure.assert_awaited_once_with("eclipse-temurin:21-jre-jammy")

        create_args = _get_create_args(mock_docker)
        expected_user = ":".join(str(v) for v in resolve_non_root_user())
        assert expected_user != "0:0"
        assert create_args[create_args.index("--name") + 1] == "onx-paper-srv"
        assert create_args[create_args.index("-p") + 1] == "25565:25565"
        assert create_args[create_args.index("--memory") + 1] == "5120m"
        assert create_args[create_args.index("--cpus") + 1] == "2"
        assert create_args[create_args.index("--cpuset-cpus") + 1] == "0,1"
        assert create_args[create_args.index("-v") + 1] == f"{srv_dir.as_posix()}:/data"
        assert create_args[create_args.index("-w") + 1] == "/data"
        assert create_args[create_args.index("--user") + 1] == expected_user
        assert "--cap-drop=ALL" in create_args
        assert "--security-opt=no-new-privileges:true" in create_args
        assert "--pids-limit=2048" in create_args
        assert "CUSTOM_ENV=123" in create_args
        assert "-XX:ActiveProcessorCount=2" in create_args
        cmd_tokens = create_args[create_args.index("eclipse-temurin:21-jre-jammy") + 1 :]
        assert cmd_tokens[-3:] == ["-jar", "/data/paper-1.20.4.jar", "nogui"]

    async def test_docker_start_forge_unix_args_missing_and_legacy_rollback(
        self, tmp_path: Path
    ) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-forge"
        unix_args_rel = "libraries/net/minecraftforge/forge/1.20.1-47.4.23/unix_args.txt"
        deployment = ServerDeployment(
            location_type=LocationType.DOCKER,
            root_path=str(srv_dir),
            startup_command=f"java @user_jvm_args.txt @{unix_args_rel} nogui",
        )
        launch_config = LaunchConfiguration(
            startup_command=["java", "@user_jvm_args.txt", f"@{unix_args_rel}", "nogui"],
            jvm_flags=("-Dfml.readTimeout=180",),
        )

        # Missing unix_args.txt fails closed without creating container
        srv_dir.mkdir(parents=True)
        with (
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
            pytest.raises(ProviderError, match="unix_args.txt"),
        ):
            await provider.start(
                server_id="forge-missing",
                config={"image": "eclipse-temurin:17-jre-jammy", "server_type": "forge"},
                deployment=deployment,
                launch_config=launch_config,
            )
        assert not [c for c in mock_docker.call_args_list if c[0] and c[0][0] == "create"]

        # Present unix_args.txt writes user_jvm_args.txt and launches via argfiles
        unix_args_file = srv_dir / unix_args_rel
        unix_args_file.parent.mkdir(parents=True)
        unix_args_file.write_text("-cp libraries/forge.jar net.minecraftforge.Main\n")
        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
        ):
            mock_docker.side_effect = [
                (1, "No such container"),
                (0, ""),
                (0, ""),
                (0, "5678\n"),
                (0, "2026-01-01T00:00:00Z\n"),
            ]
            res = await provider.start(
                server_id="forge-srv",
                config={
                    "image": "eclipse-temurin:21-jre-jammy",
                    "server_type": "forge",
                    "port": 25570,
                    "memory_min_mb": 3072,
                    "memory_max_mb": 6144,
                    "cpu_cores": 4,
                },
                deployment=deployment,
                launch_config=launch_config,
            )
        assert res.status == ServerRuntimeStatus.RUNNING
        jvm_txt = (srv_dir / "user_jvm_args.txt").read_text(encoding="utf-8")
        assert "-Xms3072M" in jvm_txt and "-Xmx6144M" in jvm_txt
        create_args = _get_create_args(mock_docker)
        assert create_args[create_args.index("eclipse-temurin:21-jre-jammy") + 1 :] == [
            "java",
            "@/data/user_jvm_args.txt",
            f"@/data/{unix_args_rel}",
            "nogui",
        ]

        # allow_legacy_run_sh fallback
        legacy_dir = tmp_path / "test_servers" / "srv-forge-legacy"
        legacy_dir.mkdir(parents=True)
        with (
            _fast_sleep(),
            patch(
                "app.modules.server.infrastructure.providers.docker.AppSettings",
                return_value=AppSettings(allow_legacy_run_sh=True),
            ),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_legacy,
        ):
            mock_legacy.side_effect = [
                (1, "No such container"),
                (0, ""),
                (0, ""),
                (0, "6789\n"),
                (0, "2026-01-01T00:00:00Z\n"),
            ]
            await provider.start(
                server_id="forge-legacy",
                config={"image": "eclipse-temurin:17-jre-jammy", "port": 25571},
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(legacy_dir),
                    startup_command="bash run.sh nogui",
                ),
                launch_config=LaunchConfiguration(startup_command=["bash", "run.sh", "nogui"]),
            )
        leg_args = _get_create_args(mock_legacy)
        assert leg_args[leg_args.index("eclipse-temurin:17-jre-jammy") + 1 :] == [
            "bash",
            "/data/run.sh",
            "nogui",
        ]

    async def test_docker_start_containment_ownership_and_puid_pgid_security(
        self, tmp_path: Path
    ) -> None:
        provider = DockerProvider()

        # Ownership failure fails closed before create
        own_dir = tmp_path / "test_servers" / "srv-own"
        own_dir.mkdir(parents=True)
        with (
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(
                provider, "_docker_command", AsyncMock(return_value=(1, "No container"))
            ) as mock_own,
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(side_effect=ContainerHardeningError("chown failed")),
            ),
            pytest.raises(ContainerHardeningError),
        ):
            await provider.start(
                server_id="ownership-fail",
                config={"image": "eclipse-temurin:21-jre-jammy"},
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER, root_path=str(own_dir)
                ),
            )
        assert not [c for c in mock_own.call_args_list if c[0] and c[0][0] == "create"]

        # Directories outside servers_data_dir raise PathContainmentError
        for outside in (tmp_path / "test_servers", tmp_path / "test_servers2" / "x"):
            outside.mkdir(parents=True, exist_ok=True)
            with (
                patch.object(provider, "_ensure_image", AsyncMock()),
                patch.object(provider, "_docker_command", AsyncMock()),
                pytest.raises(PathContainmentError),
            ):
                await provider.start(
                    server_id="srv-out",
                    config={"server_id": "srv-out"},
                    deployment=ServerDeployment(
                        location_type=LocationType.DOCKER, root_path=str(outside)
                    ),
                )

        # User env_vars cannot override panel-controlled PUID/PGID
        puid_dir = tmp_path / "test_servers" / "srv-puid"
        puid_dir.mkdir(parents=True)
        expected_user = ":".join(str(v) for v in resolve_non_root_user())
        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_puid,
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
        ):
            mock_puid.side_effect = _make_docker_command_fake("1234 172.17.0.2")
            await provider.start(
                server_id="srv-puid",
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER, root_path=str(puid_dir), startup_jar="s.jar"
                ),
                config={
                    "image": "itzg/minecraft-server:java21",
                    "port": 25565,
                    "env_vars": {"PUID": "0", "PGID": "0"},
                },
            )
        c_args = _get_create_args(mock_puid)
        envs = [c_args[i + 1] for i, tok in enumerate(c_args) if tok == "-e"]
        assert "PUID=0" not in envs and "PGID=0" not in envs
        assert f"PUID={expected_user.split(':')[0]}" in envs
        assert f"PGID={expected_user.split(':')[1]}" in envs

    @pytest.mark.parametrize("bad_network", ["host", "container:abc123"])
    async def test_docker_rejects_host_namespace_network(
        self, tmp_path: Path, bad_network: str
    ) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-net"
        srv_dir.mkdir(parents=True)
        with (
            patch.object(provider, "_ensure_image", AsyncMock()),
            pytest.raises(ValidationError, match="network"),
        ):
            await provider.start(
                server_id="srv-net",
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER, root_path=str(srv_dir), startup_jar="s.jar"
                ),
                config={"image": "eclipse-temurin:21-jre-jammy", "network": bad_network},
            )

    @pytest.mark.parametrize("bad_image", ["", "-rm", "bad image"])
    async def test_docker_rejects_unsafe_image_token(self, tmp_path: Path, bad_image: str) -> None:
        provider = DockerProvider()
        with pytest.raises(ValidationError, match="image"):
            await provider.start(
                server_id="srv-img",
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(tmp_path / "test_servers" / "srv-img"),
                    startup_jar="s.jar",
                ),
                config={"image": bad_image},
            )

    async def test_docker_command_redacts_secrets_and_rcon_avoids_exec_fallback(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        provider = DockerProvider()
        secret_pw = "SuperSecretP@ssword123!"
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.communicate = AsyncMock(
            return_value=(b"", f"daemon err: -e RCON_PASSWORD={secret_pw} invalid".encode())
        )
        with (
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch("asyncio.create_subprocess_exec", return_value=mock_proc),
            pytest.raises(ProviderError) as exc_info,
        ):
            await provider.start(
                server_id="srv-redact", config={"env_vars": {"RCON_PASSWORD": secret_pw}}
            )
        assert secret_pw not in str(exc_info.value) and "******" in str(exc_info.value)
        assert secret_pw not in caplog.text

        # RCON execution uses AsyncRCONClient cleanly even with dash-prefixed commands
        handle = ServerHandle(provider="docker", server_id="srv-rcon", external_id="onx-srv-rcon")
        sent: list[str] = []
        mock_rcon = AsyncMock()
        mock_rcon.connect, mock_rcon.close = AsyncMock(), AsyncMock()
        mock_rcon.send_command = AsyncMock(
            side_effect=lambda cmd: (sent.append(cmd), "Server output")[1]
        )
        with (
            patch.object(
                provider,
                "_resolve_rcon_credentials",
                AsyncMock(return_value=("127.0.0.1", 25575, "pw")),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.PersistentRCONClient",
                return_value=mock_rcon,
            ),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
        ):
            assert await provider.execute_command(handle, "-h") == "Server output"
        mock_docker.assert_not_called()
        assert sent == ["-h"]

    def test_command_request_rejects_control_characters(self) -> None:
        assert CommandRequest(command="say hello").command == "say hello"
        for bad in ("say hello\nstop", "help\r", "say\0payload", "a\r\nb"):
            with pytest.raises(PydanticValidationError):
                CommandRequest(command=bad)

    async def test_docker_stop_destroy_console_and_image_pull(self) -> None:
        provider = DockerProvider()
        handle = ServerHandle(provider="docker", server_id="s1", external_id="onx-s1")

        running_obs = (
            ServerRuntimeStatus.RUNNING,
            "a" * 64,
            "2026-01-01T00:00:00Z",
        )
        stopped_obs = (
            ServerRuntimeStatus.STOPPED,
            "a" * 64,
            "2026-01-01T00:00:00Z",
        )

        # Force stop -> kill; graceful RCON -> no docker stop; RCON fail -> docker stop -t 30
        with (
            patch.object(
                provider, "_observe_runtime", AsyncMock(side_effect=[running_obs, stopped_obs])
            ),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, ""))) as mk,
        ):
            await provider.stop(handle, force=True)
            mk.assert_any_await("kill", "a" * 64)

        with (
            patch.object(
                provider,
                "_observe_runtime",
                AsyncMock(side_effect=[running_obs, running_obs, stopped_obs]),
            ),
            patch.object(
                provider, "execute_command", AsyncMock(return_value="Saved the game")
            ) as m_exec,
            patch.object(provider, "_docker_command", AsyncMock()) as mk,
        ):
            await provider.stop(handle, force=False)
            assert [c.args[1] for c in m_exec.await_args_list] == ["save-all flush", "stop"]
            mk.assert_not_called()

        with (
            patch.object(
                provider, "_observe_runtime", AsyncMock(side_effect=[running_obs, stopped_obs])
            ),
            patch.object(provider, "execute_command", AsyncMock(side_effect=RuntimeError("rcon"))),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, ""))) as mk,
            pytest.raises(RuntimeError, match="rcon"),
        ):
            await provider.stop(handle, force=False)
            mk.assert_not_called()

        # Exit timeout failures raise ProviderError; missing container degrades gracefully
        with (
            patch.object(provider, "_observe_runtime", AsyncMock(return_value=running_obs)),
            patch.object(provider, "_docker_command", AsyncMock(return_value=(0, "killed"))),
            patch.object(provider, "_wait_for_container_exit", AsyncMock(side_effect=TimeoutError)),
            pytest.raises(ProviderError, match="exit is unconfirmed"),
        ):
            await provider.stop(handle, force=True)

        with patch.object(
            provider,
            "_docker_command",
            AsyncMock(return_value=(1, "Error: No such container: onx-s1")),
        ):
            await provider.stop(handle, force=True)

        # Destroy removes container & clears RCON cache, tolerating missing container / CLI
        provider._rcon_cache["s1"] = {"password": "pw"}
        with patch.object(provider, "_docker_command", AsyncMock(return_value=(0, "onx-s1"))) as mk:
            await provider.destroy(ServerHandle(provider="docker", server_id="s1", external_id=""))
            assert any("onx-s1" in c[0] for c in mk.call_args_list if c[0][:2] == ("rm", "-f"))
        assert "s1" not in provider._rcon_cache

        # Destroy removes orphaned containers discovered by new/legacy labels & volume filters
        orphan_sid = "abc12345678901234567890123456789"
        orphan_handle = ServerHandle(
            provider="docker",
            server_id=orphan_sid,
            external_id=f"onx-{orphan_sid}",
            metadata={"root_path": "/var/minecraft/servers/my-server"},
        )
        removed_targets: list[str] = []

        async def _mock_orphan_docker(*args: Any, **_kwargs: Any) -> tuple[int, str]:
            cmd = args[0]
            if cmd == "ps":
                flt = args[args.index("--filter") + 1]
                if f"label={IDENTITY.docker_label_prefix_new}.server_id=" in flt:
                    return 0, "cid_label_new_1 cid_label_new_2\n"
                if f"label={IDENTITY.docker_label_prefix_legacy}.server_id=" in flt:
                    return 0, "cid_label_leg_1\n"
                if "volume=" in flt:
                    return 0, "cid_vol_1\n"
                return 0, ""
            if cmd == "rm":
                removed_targets.append(args[2])
            return 0, ""

        with patch.object(provider, "_docker_command", side_effect=_mock_orphan_docker):
            await provider.destroy(orphan_handle)
        for expected_target in (
            f"onx-{orphan_sid}",
            f"{IDENTITY.temp_prefix_legacy}{orphan_sid}",
            "cid_label_new_1",
            "cid_label_new_2",
            "cid_label_leg_1",
            "cid_vol_1",
        ):
            assert expected_target in removed_targets

        with patch.object(
            provider, "_docker_command", AsyncMock(side_effect=FileNotFoundError("no docker"))
        ):
            await provider.destroy(handle)

        # Console logs
        with patch.object(
            provider, "_docker_command", AsyncMock(return_value=(0, "line1\nline2\n"))
        ):
            assert await provider.console(handle, tail=50) == ["line1", "line2"]

        # Image cached / pull / timeout (closing unawaited coroutine!) / failure
        with patch.object(provider, "_docker_command", AsyncMock(return_value=(0, "ok"))) as mk:
            await provider.ensure_image("eclipse-temurin:21-jre-jammy")
            mk.assert_awaited_once_with(
                "image", "inspect", "eclipse-temurin:21-jre-jammy", log_failure=False
            )

        with patch.object(
            provider, "_docker_command", AsyncMock(side_effect=[(1, "missing"), (0, "pulled")])
        ) as mk:
            await provider.ensure_image("eclipse-temurin:21-jre-jammy")
            assert mk.await_count == 2

        def _timeout_wait_for(coro: Any, **_kw: Any) -> Any:
            if inspect.iscoroutine(coro):
                coro.close()
            raise TimeoutError()

        with (
            patch.object(provider, "_docker_command", AsyncMock(return_value=(1, "missing"))),
            patch("asyncio.wait_for", side_effect=_timeout_wait_for),
            pytest.raises(ProviderError) as timeout_exc,
        ):
            await provider.ensure_image("eclipse-temurin:21-jre-jammy", timeout=5.0)
        assert timeout_exc.value.operation == "pull"

        with (
            patch.object(
                provider,
                "_docker_command",
                AsyncMock(side_effect=[(1, "missing"), (1, "network failed")]),
            ),
            pytest.raises(ProviderError, match="network failed"),
        ):
            await provider.ensure_image("eclipse-temurin:21-jre-jammy")

    async def test_resolve_docker_image_status_diagnostics_and_wait_ready(
        self, tmp_path: Path
    ) -> None:
        assert resolve_docker_image(minecraft_version="26.1") == "eclipse-temurin:25-jre"
        assert resolve_docker_image(minecraft_version="1.21.4") == "eclipse-temurin:21-jre-jammy"
        assert resolve_docker_image(minecraft_version="1.17.1") == "eclipse-temurin:17-jre-jammy"
        assert resolve_docker_image(minecraft_version="1.12.2") == "eclipse-temurin:8-jre-jammy"
        assert (
            resolve_docker_image(config={"image": "custom:1"}, minecraft_version="26.1")
            == "custom:1"
        )

        provider = DockerProvider()
        handle = ServerHandle(
            provider="docker",
            server_id="s1",
            external_id="onx-s1",
            metadata={"root_path": str(tmp_path)},
        )
        # Diagnostics matrix
        for insp, logs, exp_code in [
            (
                "1|false|\n",
                ["requires running the server with Java 25"],
                FailureCode.JAVA_VERSION_MISMATCH,
            ),
            ("137|true|\n", [], FailureCode.MEMORY_EXHAUSTED),
            ("127|false|\n", ["/bin/sh: java: not found"], FailureCode.FILE_NOT_FOUND),
            ("0|false|\n", ["listening on 25565"], None),
        ]:
            with (
                patch.object(provider, "_docker_command", AsyncMock(return_value=(0, insp))),
                patch.object(provider, "console", AsyncMock(return_value=logs)),
            ):
                diag = await provider.collect_diagnostics(handle)
                assert diag.failure_code == exp_code

        # Status matrix (structured Docker inspect format)
        import json as _json

        cid = "a" * 64
        labels = _json.dumps({"com.onx-manager.server_id": "s1"})
        base_exited = {
            "Status": "exited",
            "Running": False,
            "Paused": False,
            "Restarting": False,
            "StartedAt": "2026-01-01T00:00:00Z",
        }
        with patch.object(provider, "_docker_command", AsyncMock()) as mk:
            for state_obj, exp in [
                ({**base_exited, "ExitCode": 0, "OOMKilled": False}, ServerRuntimeStatus.STOPPED),
                (
                    {**base_exited, "ExitCode": 137, "OOMKilled": False},
                    ServerRuntimeStatus.EXITED_ERROR,
                ),
                (
                    {**base_exited, "ExitCode": 143, "OOMKilled": False},
                    ServerRuntimeStatus.EXITED_ERROR,
                ),
                (
                    {**base_exited, "ExitCode": 0, "OOMKilled": True},
                    ServerRuntimeStatus.EXITED_ERROR,
                ),
                (
                    {**base_exited, "ExitCode": 1, "OOMKilled": False},
                    ServerRuntimeStatus.EXITED_ERROR,
                ),
                (
                    {
                        "Status": "running",
                        "Running": True,
                        "Paused": False,
                        "Restarting": False,
                        "ExitCode": 0,
                        "OOMKilled": False,
                        "StartedAt": "2026-01-01T00:00:00Z",
                    },
                    ServerRuntimeStatus.RUNNING,
                ),
            ]:
                mk.return_value = (0, f"{cid}|{labels}|{_json.dumps(state_obj)}\n")
                assert await provider.status(handle) == exp

        # wait_ready success vs crash
        running_state = _json.dumps(
            {
                "Status": "running",
                "Running": True,
                "Paused": False,
                "Restarting": False,
                "ExitCode": 0,
                "OOMKilled": False,
                "StartedAt": "2026-01-01T00:00:00Z",
            }
        )

        async def _ready_cmd(*a: Any, **_kw: Any) -> tuple[int, str]:
            if "logs" in a:
                return (0, "[00:00:10 INFO] Done (10.234s)! For help, type help\n")
            if "inspect" in a:
                return (0, f"{cid}|{labels}|{running_state}\n")
            return (0, "")

        with patch.object(provider, "_docker_command", side_effect=_ready_cmd):
            assert await provider.wait_ready("s1", handle, timeout=2.0) is True

        (tmp_path / "crash-reports").mkdir()
        (tmp_path / "crash-reports" / "crash-2026-server.txt").write_text(
            "---- Minecraft Crash Report ----\n", encoding="utf-8"
        )
        with patch.object(provider, "_docker_command", AsyncMock(return_value=(0, "running 0\n"))):
            assert await provider.wait_ready("s1", handle, timeout=2.0) is False


# ── Container adoption, fingerprint & DooD path / compose policy ─────────────


def _fp_kwargs(**overrides: object) -> dict:
    kwargs: dict = {
        "image": "eclipse-temurin:21-jre-jammy",
        "memory_min": 1024,
        "memory_max": 2048,
        "cpu_cores": 0,
        "cpu_affinity": "",
        "ports": ["25565:25565"],
        "mounts": ["/data"],
        "env": {},
        "cmd": ["java", "@/data/user_jvm_args.txt", "nogui"],
        "user": "1000:1000",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "pids_limit": 2048,
    }
    kwargs.update(overrides)
    return kwargs


def test_jvm_args_digest_changes_fingerprint(tmp_path) -> None:
    srv_dir = tmp_path / "srv-jvm-fp"
    srv_dir.mkdir(parents=True)
    (srv_dir / "user_jvm_args.txt").write_text("-Xms1024M\n-Xmx2048M\n-XX:+UseG1GC\n")

    digest_a = _compute_jvm_args_digest(
        server_dir=str(srv_dir), jvm_flags=["-XX:+UseG1GC"]
    )
    digest_b = _compute_jvm_args_digest(
        server_dir=str(srv_dir), jvm_flags=["-XX:+UseZGC"]
    )
    assert digest_a and digest_b and digest_a != digest_b
    assert _compute_jvm_args_digest(server_dir=str(srv_dir), jvm_flags=["-XX:+UseG1GC"]) == digest_a
    assert _compute_jvm_args_digest(server_dir=None, jvm_flags=None) == ""

    fp_plain = _compute_config_fingerprint(**_fp_kwargs())
    fp_a = _compute_config_fingerprint(**_fp_kwargs(jvm_digest=digest_a))
    fp_b = _compute_config_fingerprint(**_fp_kwargs(jvm_digest=digest_b))
    assert len({fp_plain, fp_a, fp_b}) == 3


class TestDockerAdoptionAndDooD:
    async def test_container_adoption_foreign_unhardened_and_exited_recovery(
        self, tmp_path: Path
    ) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-adopt"
        srv_dir.mkdir(parents=True)
        deployment = ServerDeployment(
            location_type=LocationType.DOCKER, root_path=str(srv_dir), startup_jar="server.jar"
        )
        expected_user = ":".join(str(v) for v in resolve_non_root_user())
        server_cmd = build_docker_server_cmd(
            startup_command=None,
            startup_jar="server.jar",
            jvm_flags=None,
            memory_min_mb=1024,
            memory_max_mb=2048,
            cpu_cores=0,
            image="eclipse-temurin:21-jre-jammy",
            force_itzg_entrypoint=True,
        )
        from app.core.container_hardening import apply_non_root_tmp_env

        expected_env: dict[str, str] = {}
        apply_non_root_tmp_env(expected_env)
        host_mount = resolve_host_mount_path(str(srv_dir))
        fp = _compute_config_fingerprint(
            image="eclipse-temurin:21-jre-jammy",
            memory_min=1024,
            memory_max=2048,
            cpu_cores=0,
            cpu_affinity="",
            ports=["25565:25565"],
            mounts=[f"{host_mount}:/data"],
            env=expected_env,
            cmd=server_cmd,
            user=expected_user,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            pids_limit=2048,
        )
        good_inspect = {
            "State": {"Status": "running", "Pid": 7777},
            "Config": {
                "User": expected_user,
                "Labels": {
                    "com.onx-manager.server_id": "adopt-srv",
                    "com.onx-manager.config-fingerprint": fp,
                },
            },
            "HostConfig": {
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "PidsLimit": 2048,
                "NetworkMode": "bridge",
            },
            "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
        }
        with (
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(
                provider, "_docker_command", AsyncMock(return_value=(0, json.dumps(good_inspect)))
            ) as mock_cmd,
        ):
            res = await provider.start(
                server_id="adopt-srv",
                deployment=deployment,
                config={"image": "eclipse-temurin:21-jre-jammy", "port": 25565},
            )
            assert res.metadata.get("adopted") is True and res.pid == 7777
            assert res.metadata.get("session_name") == "onx-adopt-srv"
            assert not [c for c in mock_cmd.call_args_list if c[0][0] in ("create", "rm")]

        # Foreign, mismatched fingerprint, and 0:0 unhardened are all refused without rm -f
        for payload, err_match in [
            (
                {
                    "State": {"Status": "running"},
                    "Config": {"Labels": {"com.onx-manager.server_id": "other"}},
                },
                "Refusing to touch foreign container",
            ),
            (
                {
                    "State": {"Status": "running"},
                    "Config": {
                        "Labels": {
                            "com.onx-manager.server_id": "adopt-srv",
                            "com.onx-manager.config-fingerprint": "stale",
                        }
                    },
                },
                "different or legacy configuration",
            ),
            (
                {
                    "State": {"Status": "running"},
                    "Config": {
                        "User": "0:0",
                        "Labels": {
                            "com.onx-manager.server_id": "adopt-srv",
                            "com.onx-manager.config-fingerprint": fp,
                        },
                    },
                    "HostConfig": {"CapDrop": [], "SecurityOpt": [], "PidsLimit": 0},
                },
                "hardening contract",
            ),
        ]:
            with (
                patch.object(provider, "_ensure_image", AsyncMock()),
                patch.object(
                    provider, "_docker_command", AsyncMock(return_value=(0, json.dumps(payload)))
                ) as mk,
                pytest.raises(ProviderError, match=err_match),
            ):
                await provider.start(
                    server_id="adopt-srv",
                    deployment=deployment,
                    config={"image": "eclipse-temurin:21-jre-jammy", "port": 25565},
                )
            assert not [
                c for c in mk.call_args_list if c[0] and c[0][0] in ("rm", "create", "kill")
            ]

        # Exited container is removed without -f and recreated
        exited = {
            "State": {"Status": "exited", "ExitCode": 0},
            "Config": {"Labels": {"com.onx-manager.server_id": "ex-srv"}},
        }
        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mk,
        ):
            mk.side_effect = [
                (0, json.dumps(exited)),
                (0, ""),
                (0, ""),
                (0, ""),
                (0, "3333\n"),
                (0, "2026-01-01T00:00:00Z\n"),
            ]
            res2 = await provider.start(server_id="ex-srv", config={})
        assert res2.pid == 3333
        assert ("rm", "onx-ex-srv") in [c[0] for c in mk.call_args_list]

    def test_dood_host_path_resolution_and_compose_security(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            assert resolve_host_mount_path("/app/data/servers/s1") == normalize_host_path(
                "/app/data/servers/s1"
            )
            assert resolve_host_mount_path("") == ""
        with patch.dict(os.environ, {"MCS_HOST_DATA_DIR": "/legacy/srv"}, clear=True):
            assert resolve_host_mount_path("/app/data/servers/s1") == "/legacy/srv/s1"
        with patch.dict(os.environ, {"ONX_HOST_DATA_DIR": r"D:\games\onx\servers"}):
            assert (
                resolve_host_mount_path("/app/data/servers/creative")
                == "D:/games/onx/servers/creative"
            )
        with patch.dict(os.environ, {"ONX_HOST_DATA_DIR": "/srv/mc/"}):
            assert resolve_host_mount_path("/app/data/servers/../servers/lobby/") == "/srv/mc/lobby"
            assert resolve_host_mount_path("/tmp/custom-leaf") == "/srv/mc/custom-leaf"

        repo_root = Path(__file__).parents[3]
        default_cmp = yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))
        assert all(
            "docker.sock" not in str(v)
            for v in default_cmp["services"]["backend"].get("volumes", [])
        )

        dood_cmp = yaml.safe_load(
            (repo_root / "docker-compose.dood.yml").read_text(encoding="utf-8")
        )
        dood_be = dood_cmp["services"]["backend"]
        assert any("/var/run/docker.sock" in str(v) for v in dood_be.get("volumes", []))
        assert dood_be.get("user") == "root"
        assert any("ONX_HOST_DATA_DIR" in str(e) for e in dood_be.get("environment", []))

    async def test_container_installer_uses_dood_host_mount(self) -> None:
        runner = ContainerInstallerRunner()
        captured: list[str] = []

        async def _fake_exec(*args: str, **_kw: object) -> AsyncMock:
            nonlocal captured
            captured = list(args)
            proc = AsyncMock(returncode=0, wait=AsyncMock(return_value=0))

            async def _empty():
                if False:
                    yield b""

            proc.stdout = AsyncMock()
            proc.stdout.__aiter__ = lambda _s: _empty()
            return proc

        with (
            patch.dict(os.environ, {"ONX_HOST_DATA_DIR": "/srv/host/servers"}),
            patch("asyncio.create_subprocess_exec", side_effect=_fake_exec),
        ):
            async for _ in runner.run("echo test", timeout=5.0, cwd="/app/data/servers/inst-1"):
                pass
        assert captured[captured.index("-v") + 1] == "/srv/host/servers/inst-1:/data"

    async def test_dood_network_selection_rcon_ip_and_host_state_alignment(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        # 1. Default docker_network is 'bridge'; ONX_DOCKER_NETWORK=onx-dood overrides it
        with patch.dict(os.environ, {}, clear=True):
            assert AppSettings().docker_network == "bridge"
            assert resolve_docker_network() == "bridge"

        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-dood"
        srv_dir.mkdir(parents=True)
        (srv_dir / "server.properties").write_text(
            "enable-rcon=true\nrcon.port=25575\nrcon.password=secretpw\n",
            encoding="utf-8",
        )
        net_json = json.dumps(
            {
                "IPAddress": "172.17.0.99",
                "Networks": {
                    "bridge": {"IPAddress": "172.17.0.9"},
                    "onx-dood": {"IPAddress": "172.24.0.5"},
                },
            }
        )
        with (
            _fast_sleep(),
            patch.dict(
                os.environ,
                {
                    "ONX_DOCKER_NETWORK": "onx-dood",
                    "ONX_HOST_DATA_DIR": "/opt/onx/data/servers",
                    "ONX_SERVERS_DATA_DIR": str(tmp_path / "test_servers"),
                },
            ),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mock_docker,
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.allocate_host_rcon_port",
                return_value=25580,
            ),
        ):
            mock_docker.side_effect = [
                (0, ""),  # ps (live published ports)
                (1, "No such container"),  # pre-inspect
                (0, ""),  # create
                (0, ""),  # start
                (0, f"7890 {net_json}\n"),  # post-start inspect
                (0, "2026-01-01T00:00:00Z\n"),  # StartedAt inspect
            ]
            res = await provider.start(
                server_id="dood-srv",
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=str(srv_dir),
                    startup_jar="server.jar",
                ),
                config={"image": "eclipse-temurin:21-jre-jammy", "port": 25565},
            )

            create_args = _get_create_args(mock_docker)
            assert create_args[create_args.index("--network") + 1] == "onx-dood"
            assert res.metadata["network"] == "onx-dood"
            assert res.address == "172.24.0.5"
            assert provider._rcon_cache["dood-srv"]["host"] == "172.24.0.5"
            assert provider._rcon_cache["dood-srv"]["port"] == 25575

            # Branch runtime helper also respects ONX_DOCKER_NETWORK when network is omitted
            branch_args = build_branch_docker_create_args(
                container_name="onx-b-dood",
                image="eclipse-temurin:21-jre-jammy",
                export_root=srv_dir,
                uid=1000,
                gid=1000,
                server_id="dood-srv",
                branch_name="main",
                runtime_id="rt-dood",
                commit_sha="cafebabe",
                cmd=["sleep", "10"],
            )
            assert branch_args[branch_args.index("--network") + 1] == "onx-dood"

        # 2. Container IP lookup prefers ONX_DOCKER_NETWORK, falls back to IPAddress then Networks
        inspect_multi = {
            "NetworkSettings": {
                "IPAddress": "172.17.0.50",
                "Networks": {
                    "bridge": {"IPAddress": "172.17.0.2"},
                    "onx-dood": {"IPAddress": "172.24.0.12"},
                },
            }
        }
        with patch.dict(
            os.environ,
            {"ONX_DOCKER_NETWORK": "onx-dood", "ONX_HOST_DATA_DIR": "/opt/onx/data/servers"},
            clear=True,
        ):
            assert _extract_container_ip_from_inspect(inspect_multi) == "172.24.0.12"
            assert resolve_dood_rcon_endpoint(None, 25575, 25580, inspect_info=inspect_multi) == (
                "172.24.0.12",
                25575,
            )
            with patch.object(
                provider,
                "_docker_command",
                AsyncMock(return_value=(0, json.dumps(inspect_multi["NetworkSettings"]))),
            ):
                assert await provider.get_container_ip("onx-dood-srv") == "172.24.0.12"

        # Fallback to top-level IPAddress and then first non-empty Networks value
        with patch.dict(os.environ, {"ONX_DOCKER_NETWORK": "onx-missing"}, clear=True):
            assert _extract_container_ip_from_inspect(inspect_multi) == "172.17.0.50"
            inspect_no_top = {
                "NetworkSettings": {
                    "IPAddress": "",
                    "Networks": {"bridge": {"IPAddress": "172.17.0.7"}},
                }
            }
            assert _extract_container_ip_from_inspect(inspect_no_top) == "172.17.0.7"

        # Native mode (not DooD) uses 127.0.0.1 + host_rcon_port
        with (
            patch.dict(os.environ, {}, clear=True),
            patch(
                "app.modules.server.infrastructure.providers.docker._is_dood_environment",
                return_value=False,
            ),
        ):
            assert resolve_dood_rcon_endpoint("172.17.0.2", 25575, 25580) == ("127.0.0.1", 25580)

        # 3. Host-state host_root matches ${ONX_HOST_DATA_DIR}/../host-state when unset
        host_data = "/opt/onx/data/servers"
        layout = resolve_host_state_layout(
            AppSettings(
                host_data_dir=host_data,
                host_state_host_dir="",
                servers_data_dir=str(tmp_path / "test_servers"),
            )
        )
        assert layout.host_root == posixpath.normpath(f"{host_data}/../host-state")
        assert layout.host_root == "/opt/onx/data/host-state"

        # 4. resolve_host_mount_path matches configured servers_data_dir and warns on fallback
        custom_servers = tmp_path / "custom_servers"
        with patch.dict(
            os.environ,
            {
                "ONX_HOST_DATA_DIR": "/opt/onx/data/servers",
                "ONX_SERVERS_DATA_DIR": str(custom_servers),
            },
        ):
            assert (
                resolve_host_mount_path(custom_servers / "nested" / "srv-1")
                == "/opt/onx/data/servers/nested/srv-1"
            )
            assert (
                resolve_host_mount_path("/opt/onx/data/servers/already-host/srv-2")
                == "/opt/onx/data/servers/already-host/srv-2"
            )
            caplog.clear()
            assert (
                resolve_host_mount_path("/unrelated/outside/leaf") == "/opt/onx/data/servers/leaf"
            )
            assert "outside known servers directories" in caplog.text

        # 5. Compose & Nginx hardening assertions
        repo_root = Path(__file__).parents[3]
        default_cmp = yaml.safe_load((repo_root / "docker-compose.yml").read_text(encoding="utf-8"))
        be_env = default_cmp["services"]["backend"]["environment"]
        assert be_env["ONX_DEPLOYMENT_PROFILE"] == "vps"
        assert be_env["ONX_STATIC_DIR"] == "off"
        assert be_env["ONX_JWT_PRIVATE_KEY_PATH"] == "/app/config/jwt_private_key.pem"
        assert be_env["ONX_BACKUP_ENCRYPTION_KEY_PATH"] == "/app/config/backup_encryption_key.bin"
        assert be_env["ONX_MASTER_KEK_FILE"] == "/app/config/master_kek.key"
        assert "127.0.0.1:8000" in " ".join(
            default_cmp["services"]["backend"]["healthcheck"]["test"]
        )

        dood_cmp = yaml.safe_load(
            (repo_root / "docker-compose.dood.yml").read_text(encoding="utf-8")
        )
        dood_be = dood_cmp["services"]["backend"]
        assert set(dood_be["networks"]) == {"default", "onx-dood"}
        assert dood_cmp["networks"]["onx-dood"]["driver"] == "bridge"
        assert any(
            "${ONX_HOST_STATE_HOST_DIR:-${ONX_HOST_DATA_DIR}/../host-state}:/app/data/host-state"
            in str(v)
            for v in dood_be["volumes"]
        )
        assert any("ONX_DOCKER_NETWORK" in str(e) for e in dood_be["environment"])


# ── Network, RCON loopback isolation, and Windows path handling ──────────────


class TestDockerNetworkAndWindowsPolicy:
    async def test_network_ports_protocol_rcon_loopback_and_itzg(self, tmp_path: Path) -> None:
        provider = DockerProvider()

        # Bridge + dynamic container IP + RCON loopback preserved with custom host_ip
        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mk,
        ):
            mk.side_effect = _make_docker_command_fake(pid_ip="1234 172.17.0.5\n")
            res = await provider.start(
                server_id="net-1",
                config={
                    "image": "itzg/minecraft-server:latest",
                    "host_ip": "192.168.1.100",
                    "port": 25565,
                    "rcon_port": 25575,
                },
            )
        assert res.address == "172.17.0.5" and res.metadata["network"] == "bridge"
        c_args = _get_create_args(mk)
        pubs = [c_args[i + 1] for i, tok in enumerate(c_args) if tok == "-p"]
        envs = [c_args[i + 1] for i, tok in enumerate(c_args) if tok == "-e"]
        assert "192.168.1.100:25565:25565" in pubs
        assert "127.0.0.1:25575:25575" in pubs
        assert "192.168.1.100:25575:25575" not in pubs
        assert "SERVER_PORT=25565" in envs

        # UDP / both protocols & auto container_port detection from server.properties
        srv_dir = tmp_path / "srv-props"
        srv_dir.mkdir()
        (srv_dir / "server.properties").write_text(
            "server-port=25570\nenable-rcon=false\n", encoding="utf-8"
        )
        with (
            _fast_sleep(),
            patch.dict(os.environ, {"ONX_SERVERS_DATA_DIR": str(tmp_path)}),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mk2,
        ):
            mk2.side_effect = _make_docker_command_fake()
            res2 = await provider.start(
                server_id="udp-props",
                config={"port": 25570, "protocol": "both", "server_dir": str(srv_dir)},
            )
        assert res2.metadata["container_port"] == 25570
        pubs2 = [
            _get_create_args(mk2)[i + 1]
            for i, tok in enumerate(_get_create_args(mk2))
            if tok == "-p"
        ]
        assert {"25570:25570/tcp", "25570:25570/udp"}.issubset(pubs2)

        # Exposure blocks RCON port
        exp = ServerExposure(server_id="exp-srv", method=ExposureMethod.PLAYIT)
        with pytest.raises(InvalidValueError, match="must equal the server's game port"):
            exp.create_target(local_port=25575, server_port=25565, target_id="t1")
        assert 25575 in DENY_LIST_PORTS
        with pytest.raises(InvalidValueError, match="deny-list"):
            exp.create_target(local_port=25575, server_port=25575, target_id="t2")

    async def test_windows_path_normalization_and_startup_jar_extraction(self) -> None:
        assert normalize_host_path(r"C:\minecraft\servers\s1") == "C:/minecraft/servers/s1"
        assert normalize_host_path(r"D:\minecraft/servers\data") == "D:/minecraft/servers/data"
        assert normalize_host_path("") == ""

        provider = DockerProvider()
        with (
            _fast_sleep(),
            patch("app.modules.server.infrastructure.providers.docker.assert_inside_root"),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(provider, "_docker_command", AsyncMock()) as mk,
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
        ):
            mk.side_effect = _make_docker_command_fake()
            res = await provider.start(
                server_id="win-srv",
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER,
                    root_path=r"C:\minecraft\servers\win-srv",
                ),
                launch_config=LaunchConfiguration(
                    startup_jar=r"C:\minecraft\servers\win-srv\custom-paper.jar"
                ),
                config={"port": 25565},
            )
        assert res.metadata["server_dir"] == "C:/minecraft/servers/win-srv"
        c_args = _get_create_args(mk)
        assert c_args[c_args.index("-v") + 1] == "C:/minecraft/servers/win-srv:/data"
        assert c_args[c_args.index("-jar") + 1] == "/data/custom-paper.jar"


# ── Shared container hardening helpers ───────────────────────────────────────


class TestContainerHardeningHelpers:
    @pytest.mark.parametrize(
        "ids", [(0, 0), (0, 1000), (1000, 0), (-1, 1000), (1000, None), (True, 1000)]
    )
    def test_invalid_or_root_ids_fail_closed(self, ids: tuple[Any, Any]) -> None:
        with pytest.raises(ContainerHardeningError):
            resolve_non_root_user(*ids)

    def test_zero_host_ids_fallback_and_hardening_args(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("app.core.container_hardening._current_uid", lambda: 0)
        monkeypatch.setattr("app.core.container_hardening._current_gid", lambda: 0)
        assert resolve_non_root_user() == (FALLBACK_UID, FALLBACK_GID)
        args = hardening_args(1234, 5678)
        assert CAP_DROP_ALL in args and NO_NEW_PRIVILEGES in args
        assert f"--pids-limit={PIDS_LIMIT}" in args
        assert args[args.index("--user") + 1] == "1234:5678"

    @pytest.mark.parametrize(
        "bad_spec",
        ["/srv:/var/lib", "/srv:/data/../etc", "/:/data", "/srv:/data:ro", "/srv:"],
    )
    def test_validate_data_only_mounts_and_network_image_allowlist(self, bad_spec: str) -> None:
        with pytest.raises(ContainerHardeningError):
            validate_data_only_mounts(["-v", bad_spec])
        with pytest.raises(ContainerHardeningError):
            validate_data_only_mounts(["--mount", "type=bind,source=/a,target=/data"])
        for unsafe_src in (
            "relative/path",
            "/srv/../etc",
            "/etc/shadow",
            "/var/run/docker.sock",
            "/",
        ):
            with pytest.raises(ContainerHardeningError):
                data_mount_args(unsafe_src)
        assert data_mount_args("/srv/data", mount_source="/host/srv") == [
            "-v",
            "/host/srv:/data",
            "-w",
            "/data",
        ]
        assert (
            validate_docker_image(" itzg/minecraft-server:java21 ")
            == "itzg/minecraft-server:java21"
        )
        for bad_img in ("", "-rm", "bad image"):
            with pytest.raises(ValidationError):
                validate_docker_image(bad_img)
        assert validate_network_mode("bridge") == "bridge"
        for bad_net in ("host", "container:abc", "mynet", ""):
            with pytest.raises(ValidationError):
                validate_network_mode(bad_net)

    @_SKIP_POSIX_ONLY
    async def test_prepare_data_ownership_helper_fallback_timeout_and_cancel(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        srv_dir = tmp_path / "server"
        srv_dir.mkdir()
        uid, gid = resolve_non_root_user()
        calls: list[list[str]] = []

        # Helper not invoked when direct chown succeeds
        await prepare_data_ownership(
            srv_dir,
            uid=uid,
            gid=gid,
            image="alpine:3.20",
            run_docker=lambda a: (calls.append(a), (0, ""))[1],  # type: ignore[arg-type]
        )
        assert calls == []

        # PermissionError falls back to capability-restricted helper & cleans up on completion
        def _denied(_r: Path, _u: int, _g: int) -> None:
            raise PermissionError(errno.EPERM, "denied")

        monkeypatch.setattr("app.core.container_hardening._chown_tree", _denied)

        async def _helper_ok(args: list[str]) -> tuple[int, str]:
            calls.append(args)
            return 0, ""

        await prepare_data_ownership(
            srv_dir,
            uid=uid,
            gid=gid,
            image="alpine:3.20",
            mount_source="/host/srv",
            run_docker=_helper_ok,
        )
        helper_name = calls[0][calls[0].index("--name") + 1]
        assert helper_name.startswith("onx-chown-")
        assert calls[1] == ["rm", "-f", helper_name]
        helper_args = ownership_helper_args("/h", 1000, 1000, "alpine:3.20")
        assert f"--pids-limit={OWNERSHIP_HELPER_PIDS_LIMIT}" in helper_args

        # Cancel cleans up named helper container
        started = asyncio.Event()
        cancel_calls: list[list[str]] = []

        async def _hanging(args: list[str]) -> tuple[int, str]:
            cancel_calls.append(args)
            if args[:2] == ["rm", "-f"]:
                return 0, ""
            started.set()
            await asyncio.sleep(3600)
            return 0, ""

        task = asyncio.create_task(
            prepare_data_ownership(
                srv_dir, uid=uid, gid=gid, image="alpine:3.20", run_docker=_hanging
            )
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancel_calls[-1][0] == "rm"

    async def test_ensure_internal_network(self) -> None:
        calls: list[list[str]] = []

        async def _runner(args: list[str]) -> tuple[int, str]:
            calls.append(args)
            return (1, "") if args[:2] == ["network", "inspect"] else (0, "")

        assert await ensure_internal_network(run_docker=_runner) == INTERNAL_TEST_NETWORK
        assert ["network", "create", "--internal", INTERNAL_TEST_NETWORK] in calls


# ── Local-to-Docker migration, hardening audit, and Provider factory ─────────


class TestLocalToDockerAndProviderConformance:
    @pytest.mark.parametrize("bad_prov", ("local", "local_linux", "local_windows"))
    async def test_blocked_local_providers_in_schemas_and_handlers(
        self, tmp_path: Path, bad_prov: str
    ) -> None:
        with pytest.raises(PydanticValidationError):
            ServerCreateRequest(name="blocked", provider=bad_prov)
        with pytest.raises(PydanticValidationError):
            ImportServerRequest(
                import_id="0123456789abcdef",
                name="blocked",
                minecraft_version="1.20.4",
                provider=bad_prov,
            )

        res = await CreateServerHandler(EventBus()).handle(
            CreateServerCommand(
                name="blk",
                minecraft_version="1.20.4",
                provider=bad_prov,
                install_dir=str(tmp_path / "no-create"),
            )
        )
        assert res.success is False and res.error_code == "INVALID_PROVIDER"
        assert not (tmp_path / "no-create").exists()

        src = tmp_path / "src"
        src.mkdir()
        (src / "server.jar").write_bytes(b"PK")
        with patch(
            "app.modules.server.application.commands.import_server.resolve_server_dir",
            return_value=str(tmp_path / "no-import"),
        ):
            res2 = await ImportServerHandler(EventBus()).handle(
                ImportServerCommand(
                    name="blk-imp",
                    source_path=str(src),
                    minecraft_version="1.20.4",
                    provider=bad_prov,
                )
            )
        assert res2.success is False and res2.error_code == "INVALID_PROVIDER"
        assert not (tmp_path / "no-import").exists()

    async def test_migrate_legacy_local_servers_to_docker_idempotent(self) -> None:
        assert frozenset({"", "local", "local_linux", "local_windows"}) == LEGACY_LOCAL_PROVIDERS
        for plat in ("linux", "darwin", "win32"):
            with patch.object(sys, "platform", plat):
                assert default_provider_for_platform() == "docker"

        root = Path(AppSettings().servers_data_dir)
        root.mkdir(parents=True, exist_ok=True)
        srv_dir = root / "mig-srv-1"
        (srv_dir / "world").mkdir(parents=True)
        (srv_dir / "world" / "level.dat").write_bytes(b"WORLD")
        (srv_dir / IDENTITY.identity_dir_new).mkdir()
        (srv_dir / IDENTITY.identity_dir_new / IDENTITY.identity_file).write_text(
            json.dumps({"uid": "mig-srv-1", "server_id": "mig-srv-1", "provider": "local"})
        )

        async with database.session_factory() as session:
            session.add(
                ServerModel(
                    id="mig-srv-1",
                    name="Legacy",
                    server_type="vanilla",
                    minecraft_version="1.20.4",
                    provider="local",
                    location_type="local",
                    deployment_pid=4242,
                    external_id="tmux-old",
                    root_path=str(srv_dir),
                )
            )
            await session.commit()
            rep = await migrate_all_local_servers_to_docker(session)
            assert rep.migrated_count == 1 and rep.errors == ()
            row = await session.get(ServerModel, "mig-srv-1")
            assert row is not None and str(row.provider) == "docker" and row.external_id is None
            assert (srv_dir / "world" / "level.dat").read_bytes() == b"WORLD"
            rep2 = await migrate_all_local_servers_to_docker(session)
            assert rep2.migrated_count == 0 and rep2.skipped_already_docker == 1
            with pytest.raises(NotFoundError):
                await migrate_server_to_docker(session, "missing-srv")

    def test_inspect_hardening_compliance_and_branch_args(self) -> None:
        root = Path(AppSettings().servers_data_dir)
        export_root = root / "branch-export"
        export_root.mkdir(parents=True, exist_ok=True)
        b_args = build_branch_docker_create_args(
            container_name="onx-b1",
            image="eclipse-temurin:21-jre-jammy",
            network="bridge",
            memory_max_mb=1024,
            cpu_cores=2,
            export_root=export_root,
            uid=1000,
            gid=1000,
            server_id="srv-b",
            branch_name="main",
            runtime_id="rt-1",
            commit_sha="deadbeef",
            cmd=["sleep", "30"],
        )
        assert "--cap-drop=ALL" in b_args and "--security-opt=no-new-privileges:true" in b_args
        assert "--privileged" not in b_args and "--read-only" not in b_args

        bad_inspect = {
            "Config": {"User": "1000:1000"},
            "HostConfig": {
                "Privileged": True,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges:true"],
                "PidsLimit": 2048,
                "NetworkMode": "bridge",
                "ReadonlyRootfs": False,
            },
            "Mounts": [{"Destination": "/data", "Source": "/srv/data"}],
        }
        ok, reason = _inspect_hardening_compliance(
            bad_inspect, expected_user="1000:1000", expected_network="bridge"
        )
        assert ok is False and "privileged" in reason

    async def test_provider_factory_and_exception_contract(self) -> None:
        factory = ProviderFactory()
        with pytest.raises(ValueError, match="No provider"):
            factory.get("missing")

        types_list = provider_factory.list_types()
        assert "docker" in types_list and "local" not in types_list
        assert isinstance(provider_factory.get("docker"), ServerProvider)
        assert isinstance(get_dynamic_local_ip(), str)

        # Operational failure raises ProviderError (subclass of MCSError)
        docker = DockerProvider()
        with (
            patch.object(
                docker,
                "_docker_command",
                AsyncMock(side_effect=ProviderError("docker", "console", "daemon died")),
            ),
            pytest.raises(MCSError) as exc_info,
        ):
            await docker.console(
                ServerHandle(provider="docker", server_id="s1", external_id="onx-s1")
            )
        assert isinstance(exc_info.value, ProviderError)


class TestSpawnOwnershipAndLiveness:
    def test_write_user_jvm_args_oserror_propagates(self, tmp_path: Path, monkeypatch) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "srv-jvm"
        srv_dir.mkdir()

        def _denied_fsync(_fd: int) -> None:
            raise OSError(13, "Permission denied")

        monkeypatch.setattr(os, "fsync", _denied_fsync)
        with pytest.raises(ProviderError) as exc_info:
            provider._write_user_jvm_args(str(srv_dir), 1024, 2048, 0)
        assert "user_jvm_args.txt" in str(exc_info.value)
        assert "Permission denied" in str(exc_info.value)
        assert exc_info.value.details.get("path", "").endswith("user_jvm_args.txt")

    def test_parse_post_start_inspect_expanded_and_legacy(self) -> None:
        from app.modules.server.infrastructure.providers.docker import (
            _parse_post_start_inspect,
        )

        pid, _ip, state = _parse_post_start_inspect("4567|running|true|0|false|{}")
        assert pid == 4567
        assert state["verified"] is True and state["running"] is True

        pid, _ip, state = _parse_post_start_inspect("0|exited|false|1|false|{}")
        assert pid is None or pid == 0
        assert state["verified"] is True and state["running"] is False
        assert state["exit_code"] == 1 and state["status"] == "exited"

        pid, ip, state = _parse_post_start_inspect("1234 172.17.0.2")
        assert pid == 1234 and ip == "172.17.0.2"
        assert state["verified"] is False

    async def _start_with_post_inspect(
        self, tmp_path: Path, post_inspect: str
    ) -> tuple[object, AsyncMock]:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-live"
        srv_dir.mkdir(parents=True, exist_ok=True)

        async def _cmd(*args: object, **_kwargs: object) -> tuple[int, str]:
            if args and args[0] == "inspect" and "{{json .}}" in args:
                return (1, "No such container")
            if args and args[0] == "create":
                return (0, "created-container-id")
            if args and args[0] == "start":
                return (0, "")
            if args and args[0] == "inspect" and any("State.Pid" in str(a) for a in args):
                return (0, post_inspect)
            if args and args[0] == "logs":
                return (0, "crash boom\nsecond line\n")
            return (0, "2026-01-01T00:00:00Z\n")

        with (
            _fast_sleep(),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(
                provider, "_docker_command", AsyncMock(side_effect=_cmd)
            ) as mock_docker,
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ),
        ):
            result = await provider.start(
                server_id="srv-live",
                config={"image": "eclipse-temurin:21-jre-jammy", "port": 25565},
                deployment=ServerDeployment(
                    location_type=LocationType.DOCKER, root_path=str(srv_dir)
                ),
            )
        return result, mock_docker

    async def test_start_exited_immediately_never_reports_running(self, tmp_path: Path) -> None:
        with pytest.raises(ProviderError) as exc_info:
            await self._start_with_post_inspect(tmp_path, "0|exited|false|1|false|{}")
        assert "exited immediately" in str(exc_info.value)
        assert exc_info.value.details.get("exit_code") == 1
        assert "crash boom" in exc_info.value.details.get("container_logs", [])

    async def test_start_running_post_inspect_reports_running(self, tmp_path: Path) -> None:
        result, _mock = await self._start_with_post_inspect(
            tmp_path, "4567|running|true|0|false|{}"
        )
        assert result.status == ServerRuntimeStatus.RUNNING  # type: ignore[attr-defined]
        assert result.pid == 4567  # type: ignore[attr-defined]

    async def test_prepare_environment_owns_ownership_and_start_skips_repeat(
        self, tmp_path: Path
    ) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "test_servers" / "srv-prep"
        srv_dir.mkdir(parents=True)
        config: dict[str, Any] = {"image": "eclipse-temurin:21-jre-jammy", "port": 25565}
        deployment = ServerDeployment(
            location_type=LocationType.DOCKER, root_path=str(srv_dir)
        )

        async def _cmd(*args: object, **_kwargs: object) -> tuple[int, str]:
            if args and args[0] == "inspect" and "{{json .}}" in args:
                return (1, "No such container")
            if args and args[0] == "inspect" and any("State.Pid" in str(a) for a in args):
                return (0, "4567|running|true|0|false|{}")
            if args and args[0] == "create":
                return (0, "created-container-id")
            return (0, "2026-01-01T00:00:00Z\n")

        with (
            _fast_sleep(),
            patch.object(provider, "ensure_image", AsyncMock()),
            patch.object(provider, "_ensure_image", AsyncMock()),
            patch.object(
                provider, "_docker_command", AsyncMock(side_effect=_cmd)
            ),
            patch(
                "app.modules.server.infrastructure.providers.docker.prepare_data_ownership",
                AsyncMock(),
            ) as mock_own,
        ):
            await provider.prepare_environment(
                server_id="srv-prep", config=config, deployment=deployment
            )
            assert mock_own.await_count == 1
            assert config.get("_ownership_prepared") is True
            result = await provider.start(
                server_id="srv-prep", config=config, deployment=deployment
            )
            # Ownership was prepared before the bounded spawn; start must
            # not repeat it inside the spawn window.
            assert mock_own.await_count == 1
            assert "_ownership_prepared" not in config
        assert result.status == ServerRuntimeStatus.RUNNING

    @_SKIP_POSIX_ONLY
    def test_chown_tree_skips_matching_entries(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.core.container_hardening import _chown_tree

        root = tmp_path / "data"
        root.mkdir()
        (root / "file.txt").write_text("x", encoding="utf-8")
        sub = root / "sub"
        sub.mkdir()
        (sub / "nested.txt").write_text("y", encoding="utf-8")
        current = os.lstat(root)
        calls: list[tuple[str, int, int]] = []
        monkeypatch.setattr(
            os, "lchown", lambda path, uid, gid: calls.append((str(path), uid, gid))
        )
        _chown_tree(root, current.st_uid, current.st_gid)
        assert calls == []
        _chown_tree(root, current.st_uid + 1, current.st_gid)
        assert len(calls) == 4


# --- Host-state RCON metadata, symlink-safe writes, JVM token rejection ---

_BAD_JVM_TOKENS = (
    "-Xmx2G -Xms1G",
    "-Xmx2G\t-Xms1G",
    "-Xmx2G\n-Xms1G",
    "-Xmx2G\r-Xms1G",
    "-javaagent:/tmp/evil.jar",
    "-XX:OnError=evil",
    "-agentpath:/tmp/evil.so",
    "@argfile.txt",
    "-XX:VMOptionsFile=/tmp/evil",
)


class TestJvmTokenRejection:
    @pytest.mark.parametrize("token", _BAD_JVM_TOKENS)
    def test_java_arguments_reject_bad_tokens(self, token: str) -> None:
        from app.modules.server.domain.value_objects import JavaArguments

        with pytest.raises(InvalidValueError):
            JavaArguments([token])

    @pytest.mark.parametrize("token", _BAD_JVM_TOKENS)
    def test_launch_configuration_rejects_bad_jvm_flags(self, token: str) -> None:
        with pytest.raises(InvalidValueError):
            LaunchConfiguration(jvm_flags=(token,))

    def test_valid_jvm_tokens_accepted(self) -> None:
        from app.modules.server.domain.value_objects import JavaArguments

        args = JavaArguments(["-Xmx2G", "--add-opens=java.base/java.lang=ALL-UNNAMED"])
        assert args.as_list() == ["-Xmx2G", "--add-opens=java.base/java.lang=ALL-UNNAMED"]
        lc = LaunchConfiguration(jvm_flags=("-Xms512M",))
        assert lc.jvm_flags == ("-Xms512M",)

    @pytest.mark.parametrize("token", _BAD_JVM_TOKENS)
    def test_docker_flag_resolution_rejects_bad_tokens(self, token: str) -> None:
        from app.modules.server.infrastructure.providers.docker import _resolve_jvm_flags

        with pytest.raises(ProviderError):
            _resolve_jvm_flags(None, {"java_args": [token]})

    @pytest.mark.parametrize("token", _BAD_JVM_TOKENS)
    def test_write_user_jvm_args_rejects_bad_tokens(self, tmp_path: Path, token: str) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "srv-jvm-tokens"
        srv_dir.mkdir()
        with pytest.raises(ProviderError):
            provider._write_user_jvm_args(
                str(srv_dir), 1024, 2048, 0, cfg={"java_args": [token]}
            )
        assert not (srv_dir / "user_jvm_args.txt").exists()


class TestHostStateRconAndJvmWritesCrossPlatform:
    def _layout_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from app.core.host_state import ensure_host_state_layout

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        return ensure_host_state_layout()

    def test_persist_and_read_rcon_port_uses_server_meta_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.infrastructure.providers.docker import (
            _persist_rcon_port,
            _read_persisted_rcon_port,
            _remove_persisted_rcon_port,
        )

        layout = self._layout_env(tmp_path, monkeypatch)
        srv_dir = tmp_path / "servers" / "srv-rcon"
        srv_dir.mkdir(parents=True)

        _persist_rcon_port("srv-rcon", host_rcon_port=26001, container_rcon_port=25575)
        meta_file = layout.server_meta_dir("srv-rcon") / "rcon-runtime.json"
        assert meta_file.is_file()
        assert json.loads(meta_file.read_text(encoding="utf-8"))["rcon_port"] == 26001
        assert not (srv_dir / ".onx-manager" / "rcon-runtime.json").exists()
        assert _read_persisted_rcon_port("srv-rcon", srv_dir) == 26001

        assert _remove_persisted_rcon_port("srv-rcon", str(srv_dir)) is True
        assert not meta_file.exists()
        assert _read_persisted_rcon_port("srv-rcon", srv_dir) is None

    def test_jvm_write_succeeds_for_regular_target(self, tmp_path: Path) -> None:
        provider = DockerProvider()
        srv_dir = tmp_path / "srv-jvm-ok"
        srv_dir.mkdir()
        provider._write_user_jvm_args(str(srv_dir), 512, 4096, 2)
        content = (srv_dir / "user_jvm_args.txt").read_text(encoding="utf-8")
        assert "-Xms512M" in content and "-Xmx4096M" in content
        assert list(srv_dir.glob(".jvm-*.tmp")) == []


@_SKIP_POSIX_ONLY
class TestHostStateRconAndJvmWrites:
    def _layout_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        from app.core.host_state import ensure_host_state_layout

        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        return ensure_host_state_layout()

    def test_legacy_rcon_port_read_is_safe_and_rejects_symlinks(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.infrastructure.providers.docker import (
            _read_persisted_rcon_port,
        )

        layout = self._layout_env(tmp_path, monkeypatch)
        srv_dir = tmp_path / "servers" / "srv-legacy"
        legacy_dir = srv_dir / ".onx-manager"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "rcon-runtime.json").write_text(
            json.dumps({"rcon_port": 26002}), encoding="utf-8"
        )
        assert _read_persisted_rcon_port("srv-legacy", srv_dir) == 26002

        # Symlinked legacy parent must not be followed.
        outside_dir = tmp_path / "outside-legacy"
        outside_dir.mkdir()
        (outside_dir / "rcon-runtime.json").write_text(
            json.dumps({"rcon_port": 26003}), encoding="utf-8"
        )
        srv_link = tmp_path / "servers" / "srv-legacy-link"
        srv_link.mkdir(parents=True)
        (srv_link / ".onx-manager").symlink_to(outside_dir, target_is_directory=True)
        assert _read_persisted_rcon_port("srv-legacy-link", srv_link) is None

        # Symlinked meta parent must not be followed.
        meta_link = layout.server_meta_dir("srv-legacy") / "meta-link-target"
        meta_link.mkdir(parents=True, exist_ok=True)
        (meta_link / "rcon-runtime.json").write_text(
            json.dumps({"rcon_port": 26004}), encoding="utf-8"
        )
        linked_meta = layout.server_meta / "srv-legacy2"
        linked_meta.symlink_to(meta_link, target_is_directory=True)
        assert _read_persisted_rcon_port("srv-legacy2", srv_dir) is None

        # Symlinked meta leaf must not be followed.
        meta_dir = layout.server_meta_dir("srv-legacy3")
        meta_dir.mkdir(parents=True, exist_ok=True)
        outside_file = tmp_path / "outside-rcon.json"
        outside_file.write_text(json.dumps({"rcon_port": 26005}), encoding="utf-8")
        (meta_dir / "rcon-runtime.json").symlink_to(outside_file)
        assert _read_persisted_rcon_port("srv-legacy3", srv_dir) is None

    def test_rcon_port_dangling_meta_empty_dir_and_directory_legacy_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app.modules.server.infrastructure.providers.docker import (
            _persist_rcon_port,
            _read_persisted_rcon_port,
            _remove_persisted_rcon_port,
        )

        layout = self._layout_env(tmp_path, monkeypatch)
        srv_dir = tmp_path / "servers" / "srv-edge"
        legacy_dir = srv_dir / ".onx-manager"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "rcon-runtime.json").write_text(
            json.dumps({"rcon_port": 26006}), encoding="utf-8"
        )

        # Dangling symlinked meta dir must not fall back to container-writable server_dir.
        (layout.server_meta / "srv-dangling").symlink_to(tmp_path / "does-not-exist")
        assert _read_persisted_rcon_port("srv-dangling", srv_dir) is None

        # Empty server_dir must not resolve Path("") to CWD.
        monkeypatch.chdir(srv_dir)
        assert _read_persisted_rcon_port("srv-empty-dir", "") is None

        # Hostile directory at legacy rcon-runtime.json must not crash or skip meta cleanup.
        srv_dir_hostile = tmp_path / "servers" / "srv-hostile"
        (srv_dir_hostile / ".onx-manager" / "rcon-runtime.json").mkdir(parents=True)
        _persist_rcon_port("srv-hostile", host_rcon_port=26007, container_rcon_port=25575)
        meta_file = layout.server_meta_dir("srv-hostile") / "rcon-runtime.json"
        assert meta_file.is_file()
        assert _remove_persisted_rcon_port("srv-hostile", str(srv_dir_hostile)) is True
        assert not meta_file.exists()

    def test_jvm_write_rejects_symlink_leaf_and_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._layout_env(tmp_path, monkeypatch)
        provider = DockerProvider()
        outside = tmp_path / "outside-jvm.txt"
        outside.write_text("victim", encoding="utf-8")

        srv_dir = tmp_path / "srv-jvm-leaf"
        srv_dir.mkdir()
        (srv_dir / "user_jvm_args.txt").symlink_to(outside)
        with pytest.raises(ProviderError):
            provider._write_user_jvm_args(str(srv_dir), 1024, 2048, 0)
        assert outside.read_text(encoding="utf-8") == "victim"
        assert (srv_dir / "user_jvm_args.txt").is_symlink()

        real_dir = tmp_path / "real-srv"
        real_dir.mkdir()
        link_dir = tmp_path / "srv-jvm-parent-link"
        link_dir.symlink_to(real_dir, target_is_directory=True)
        with pytest.raises(ProviderError):
            provider._write_user_jvm_args(str(link_dir), 1024, 2048, 0)
        assert not (real_dir / "user_jvm_args.txt").exists()


@_SKIP_POSIX_ONLY
class TestLocalFsSymlinkSafety:
    def test_delete_and_delete_dir_unlink_symlinks_without_chmod(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.infrastructure.fs import LocalFileSystem

        fs = LocalFileSystem()
        target_file = tmp_path / "target.txt"
        target_file.write_text("keep", encoding="utf-8")
        os.chmod(target_file, 0o600)
        link_file = tmp_path / "link.txt"
        link_file.symlink_to(target_file)
        fs.delete(str(link_file))
        assert not os.path.lexists(link_file)
        assert target_file.read_text(encoding="utf-8") == "keep"
        assert (target_file.stat().st_mode & 0o777) == 0o600

        dangling = tmp_path / "dangling.txt"
        dangling.symlink_to(tmp_path / "missing-target.txt")
        fs.delete(str(dangling))
        assert not os.path.lexists(dangling)

        target_dir = tmp_path / "target-dir"
        target_dir.mkdir()
        (target_dir / "inner.txt").write_text("inner", encoding="utf-8")
        link_dir = tmp_path / "link-dir"
        link_dir.symlink_to(target_dir, target_is_directory=True)
        fs.delete_dir(str(link_dir))
        assert not os.path.lexists(link_dir)
        assert (target_dir / "inner.txt").read_text(encoding="utf-8") == "inner"

    def test_force_rm_error_handler_unlinks_symlink_without_chmod_target(
        self, tmp_path: Path
    ) -> None:
        from app.modules.server.infrastructure.fs import LocalFileSystem

        target_file = tmp_path / "handler-target.txt"
        target_file.write_text("keep", encoding="utf-8")
        os.chmod(target_file, 0o600)
        link_file = tmp_path / "handler-link.txt"
        link_file.symlink_to(target_file)
        LocalFileSystem._force_rm_error_handler(os.unlink, str(link_file), None)
        assert not os.path.lexists(link_file)
        assert (target_file.stat().st_mode & 0o777) == 0o600

        dangling = tmp_path / "handler-dangling.txt"
        dangling.symlink_to(tmp_path / "missing.txt")
        LocalFileSystem._force_rm_error_handler(os.unlink, str(dangling), None)
        assert not os.path.lexists(dangling)

    def test_docker_root_cleanup_command_flags_and_dood_path(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        from app.modules.server.infrastructure import fs as fs_mod
        from app.modules.server.infrastructure.fs import LocalFileSystem

        servers_root = (tmp_path / "servers").resolve()
        target = servers_root / "srv-cleanup"
        target.mkdir(parents=True)
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(servers_root))
        monkeypatch.setenv("ONX_HOST_DATA_DIR", "/srv/host/servers")

        calls: list[list[str]] = []

        def _fake_run(args: list[str], **_kwargs: Any) -> Any:
            calls.append(list(args))
            return SimpleNamespace(returncode=0)

        monkeypatch.setattr(fs_mod.shutil, "which", lambda _name: "/usr/bin/docker")
        monkeypatch.setattr(fs_mod.subprocess, "run", _fake_run)
        LocalFileSystem._try_docker_root_cleanup(target)

        run_calls = [c for c in calls if len(c) > 1 and c[1] == "run"]
        assert len(run_calls) == 1
        cmd = run_calls[0]
        assert "--cap-drop=ALL" in cmd
        assert "--security-opt=no-new-privileges:true" in cmd
        assert "--network=none" in cmd
        assert "--pids-limit=64" in cmd
        assert "-v" not in cmd
        mount = next(arg for arg in cmd if arg.startswith("type=bind,"))
        assert mount == "type=bind,src=/srv/host/servers/srv-cleanup,dst=/target"

        # A symlink target is never handed to the cleanup container.
        calls.clear()
        link_target = servers_root / "srv-cleanup-link"
        link_target.symlink_to(target, target_is_directory=True)
        LocalFileSystem._try_docker_root_cleanup(link_target)
        assert calls == []
