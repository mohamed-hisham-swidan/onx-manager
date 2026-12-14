"""Tests for Java runtime vs. addon JAR bytecode compatibility guard."""

from __future__ import annotations

import hashlib
import io
import json
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.event_bus import EventBus
from app.core.exceptions import InvalidPluginJarError
from app.modules.plugin.application.commands.install_modrinth_plugin import (
    InstallModrinthPluginCommand,
    InstallModrinthPluginHandler,
)
from app.modules.plugin.application.commands.upload_mod import (
    UploadModCommand,
    UploadModHandler,
)
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    check_jar_java_compatibility,
    detect_jar_required_java_version,
    parse_jar_metadata,
    validate_addon_jar,
)
from app.modules.plugin.infrastructure.providers.base import (
    PluginFile,
    PluginVersionInfo,
)
from app.modules.server.domain.aggregate import Server
from app.modules.server.domain.value_objects import (
    JavaArguments,
    LocationType,
    MemoryAllocation,
    PortNumber,
    ServerDeployment,
    ServerProperties,
    ServerType,
)
from app.modules.shared.value_objects import MinecraftVersion, ServerId
from tests.helpers import make_jar_bytes


def _classfile_bytes(major_version: int) -> bytes:
    """Build minimal valid JVM classfile header with the given major version."""
    return b"\xca\xfe\xba\xbe" + struct.pack(">HH", 0, major_version) + b"\x00\x00"


def _make_plugin_jar(
    *,
    name: str = "GuardTestPlugin",
    version: str = "1.0.0",
    base_major: int = 65,
    mr_versions: dict[int, int] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("plugin.yml", f"name: {name}\nversion: {version}\nmain: com.example.Main\n")
        zf.writestr("com/example/Main.class", _classfile_bytes(base_major))
        if mr_versions:
            for java_ver, class_major in mr_versions.items():
                zf.writestr(
                    f"META-INF/versions/{java_ver}/com/example/NewFeature.class",
                    _classfile_bytes(class_major),
                )
    return buf.getvalue()


def _make_fabric_mod_jar(
    *,
    mod_id: str = "guardmod",
    version: str = "1.0.0",
    base_major: int = 65,
    mr_versions: dict[int, int] | None = None,
) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "fabric.mod.json",
            json.dumps({"schemaVersion": 1, "id": mod_id, "name": mod_id, "version": version}),
        )
        zf.writestr("com/example/ModInit.class", _classfile_bytes(base_major))
        if mr_versions:
            for java_ver, class_major in mr_versions.items():
                zf.writestr(
                    f"META-INF/versions/{java_ver}/com/example/NewInit.class",
                    _classfile_bytes(class_major),
                )
    return buf.getvalue()


def _make_server(tmp_path: Path, *, server_type: ServerType, mc: str) -> Server:
    srv_dir = tmp_path / "srv"
    srv_dir.mkdir(parents=True, exist_ok=True)
    return Server.create(
        server_id=ServerId("srv-java-guard"),
        name="JavaGuardSrv",
        server_type=server_type,
        minecraft_version=MinecraftVersion.parse(mc),
        memory=MemoryAllocation(1024, 2048),
        java_args=JavaArguments(),
        properties=ServerProperties(port=PortNumber(25565)),
        deployment=ServerDeployment(
            location_type=LocationType.DOCKER,
            root_path=str(srv_dir),
            startup_jar="server.jar",
        ),
    )


def test_validate_addon_jar_detects_java_bytecode_and_respects_mr_jars() -> None:
    # Java 25 (major 69) plugin JAR
    j25_jar = _make_plugin_jar(base_major=69)
    meta_j25 = validate_addon_jar("plugin-j25.jar", j25_jar, server_type="paper")
    assert meta_j25.required_java_version == 25
    ok, target, reason = check_jar_java_compatibility(
        meta_j25.required_java_version, minecraft_version="1.21.4"
    )
    assert ok is False
    assert target == 21
    assert reason is not None and "Java 25" in reason and "Java 21" in reason

    # Multi-Release JAR: base Java 21 (65) + META-INF/versions/25/ (69) -> accepted on Java 21
    mr_jar = _make_plugin_jar(base_major=65, mr_versions={25: 69})
    meta_mr = validate_addon_jar("plugin-mr.jar", mr_jar, server_type="paper")
    assert meta_mr.required_java_version == 21
    ok_mr, target_mr, reason_mr = check_jar_java_compatibility(
        meta_mr.required_java_version, minecraft_version="1.21.4"
    )
    assert ok_mr is True
    assert target_mr == 21
    assert reason_mr is None


@pytest.mark.asyncio
async def test_modrinth_install_falls_back_when_latest_requires_java_25(tmp_path: Path) -> None:
    server = _make_server(tmp_path, server_type=ServerType.PAPER, mc="1.21.4")
    j25_bytes = _make_plugin_jar(name="MyPlugin", version="2.0.0", base_major=69)
    j21_bytes = _make_plugin_jar(name="MyPlugin", version="1.9.0", base_major=65)

    v_new = PluginVersionInfo(
        version_id="ver-200",
        project_id="proj-1",
        name="MyPlugin 2.0.0",
        version_number="2.0.0",
        game_versions=["1.21.4"],
        loaders=["paper"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/myplugin-2.0.0.jar",
                filename="myplugin-2.0.0.jar",
                primary=True,
                size_bytes=len(j25_bytes),
                sha1=hashlib.sha1(j25_bytes).hexdigest(),
                sha512=hashlib.sha512(j25_bytes).hexdigest(),
            )
        ],
        date_published="2026-04-01T00:00:00Z",
    )
    v_old = PluginVersionInfo(
        version_id="ver-190",
        project_id="proj-1",
        name="MyPlugin 1.9.0",
        version_number="1.9.0",
        game_versions=["1.21.4"],
        loaders=["paper"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/myplugin-1.9.0.jar",
                filename="myplugin-1.9.0.jar",
                primary=True,
                size_bytes=len(j21_bytes),
                sha1=hashlib.sha1(j21_bytes).hexdigest(),
                sha512=hashlib.sha512(j21_bytes).hexdigest(),
            )
        ],
        date_published="2026-02-01T00:00:00Z",
    )

    provider = MagicMock()
    provider.name = "modrinth"
    provider.get_project = AsyncMock(
        return_value=SimpleNamespace(
            project_id="proj-1",
            slug="myplugin",
            title="MyPlugin",
            description="Test",
            author="dev",
            server_side="required",
            icon_url=None,
        )
    )
    provider.get_project_versions = AsyncMock(
        return_value=SimpleNamespace(items=[v_new, v_old])
    )

    async def fake_download(url: str, **_kw: object) -> bytes:
        return j25_bytes if "2.0.0" in url else j21_bytes

    provider.download = AsyncMock(side_effect=fake_download)

    mock_uow = MagicMock()
    mock_uow.__aenter__ = AsyncMock(return_value=mock_uow)
    mock_uow.__aexit__ = AsyncMock(return_value=None)
    mock_uow.session = MagicMock()
    mock_uow.commit = AsyncMock()
    mock_uow.add_event = MagicMock()

    mock_srv_repo = MagicMock()
    mock_srv_repo.get = AsyncMock(return_value=server)
    mock_plugin_repo = MagicMock()
    mock_plugin_repo.list_all_by_server = AsyncMock(return_value=[])
    mock_plugin_repo.save = AsyncMock()

    handler = InstallModrinthPluginHandler(event_bus=EventBus(), provider=provider)
    with (
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.UnitOfWork",
            return_value=mock_uow,
        ),
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.SQLServerRepository",
            return_value=mock_srv_repo,
        ),
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.SQLPluginRepository",
            return_value=mock_plugin_repo,
        ),
    ):
        res = await handler.handle(
            InstallModrinthPluginCommand(server_id="srv-java-guard", project_id="proj-1")
        )

    assert res.success is True
    assert res.data is not None
    assert res.data["version"] == "1.9.0"
    assert res.data["filename"] == "myplugin-1.9.0.jar"
    assert res.data["notice_kind"] == "java_fallback"
    assert "Java 25" in res.data["notice"] and "Java 21" in res.data["notice"]
    assert (tmp_path / "srv" / "plugins" / "myplugin-1.9.0.jar").is_file()
    assert not (tmp_path / "srv" / "plugins" / "myplugin-2.0.0.jar").exists()


@pytest.mark.asyncio
async def test_modrinth_install_fails_fast_when_only_java_25_exists(tmp_path: Path) -> None:
    server = _make_server(tmp_path, server_type=ServerType.PAPER, mc="1.21.4")
    j25_bytes = _make_plugin_jar(name="FutureOnly", version="3.0.0", base_major=69)
    v_j25 = PluginVersionInfo(
        version_id="ver-300",
        project_id="proj-2",
        name="FutureOnly 3.0.0",
        version_number="3.0.0",
        game_versions=["1.21.4"],
        loaders=["paper"],
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/futureonly-3.0.0.jar",
                filename="futureonly-3.0.0.jar",
                primary=True,
                size_bytes=len(j25_bytes),
                sha1=hashlib.sha1(j25_bytes).hexdigest(),
                sha512=hashlib.sha512(j25_bytes).hexdigest(),
            )
        ],
        date_published="2026-04-01T00:00:00Z",
    )

    provider = MagicMock()
    provider.name = "modrinth"
    provider.get_project = AsyncMock(return_value=None)
    provider.get_project_versions = AsyncMock(return_value=SimpleNamespace(items=[v_j25]))
    provider.download = AsyncMock(return_value=j25_bytes)

    mock_uow = MagicMock()
    mock_uow.__aenter__ = AsyncMock(return_value=mock_uow)
    mock_uow.__aexit__ = AsyncMock(return_value=None)
    mock_uow.session = MagicMock()
    mock_uow.commit = AsyncMock()

    mock_srv_repo = MagicMock()
    mock_srv_repo.get = AsyncMock(return_value=server)
    mock_plugin_repo = MagicMock()
    mock_plugin_repo.list_all_by_server = AsyncMock(return_value=[])

    handler = InstallModrinthPluginHandler(event_bus=EventBus(), provider=provider)
    with (
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.UnitOfWork",
            return_value=mock_uow,
        ),
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.SQLServerRepository",
            return_value=mock_srv_repo,
        ),
        patch(
            "app.modules.plugin.application.commands.install_modrinth_plugin.SQLPluginRepository",
            return_value=mock_plugin_repo,
        ),
    ):
        res = await handler.handle(
            InstallModrinthPluginCommand(server_id="srv-java-guard", project_id="proj-2")
        )

    assert res.success is False
    assert res.error_code == "NO_COMPATIBLE_VERSION"
    assert res.error is not None and "Java 25" in res.error and "Java 21" in res.error
    assert not (tmp_path / "srv" / "plugins" / "futureonly-3.0.0.jar").exists()


@pytest.mark.asyncio
async def test_manual_upload_rejects_java_25_and_accepts_mr_jar_on_java_21(
    tmp_path: Path,
) -> None:
    server = _make_server(tmp_path, server_type=ServerType.FABRIC, mc="1.21.4")
    j25_mod = _make_fabric_mod_jar(mod_id="badmod", base_major=69)
    mr_mod = _make_fabric_mod_jar(mod_id="goodmrmod", base_major=65, mr_versions={25: 69})

    mock_uow = MagicMock()
    mock_uow.__aenter__ = AsyncMock(return_value=mock_uow)
    mock_uow.__aexit__ = AsyncMock(return_value=None)
    mock_uow.session = MagicMock()
    mock_uow.commit = AsyncMock()
    mock_uow.add_event = MagicMock()

    mock_srv_repo = MagicMock()
    mock_srv_repo.get = AsyncMock(return_value=server)
    mock_plugin_repo = MagicMock()
    mock_plugin_repo.list_all_by_server = AsyncMock(return_value=[])
    mock_plugin_repo.save = AsyncMock()

    handler = UploadModHandler(event_bus=EventBus())
    with (
        patch(
            "app.modules.plugin.application.commands.upload_mod.UnitOfWork",
            return_value=mock_uow,
        ),
        patch(
            "app.modules.plugin.application.commands.upload_mod.SQLServerRepository",
            return_value=mock_srv_repo,
        ),
        patch(
            "app.modules.plugin.application.commands.upload_mod.SQLPluginRepository",
            return_value=mock_plugin_repo,
        ),
    ):
        with pytest.raises(InvalidPluginJarError, match=r"Java 25.*Java 21"):
            await handler.handle(
                UploadModCommand(
                    server_id="srv-java-guard",
                    filename="badmod-1.0.jar",
                    file_content=j25_mod,
                )
            )
        assert not (tmp_path / "srv" / "mods" / "badmod-1.0.jar").exists()

        res_ok = await handler.handle(
            UploadModCommand(
                server_id="srv-java-guard",
                filename="goodmrmod-1.0.jar",
                file_content=mr_mod,
            )
        )
        assert res_ok.success is True
        assert (tmp_path / "srv" / "mods" / "goodmrmod-1.0.jar").is_file()


def _make_classfile_bytes(java_major: int) -> bytes:
    """Build a minimal valid JVM .class header (magic + minor=0 + major=44+java_major)."""
    return b"\xca\xfe\xba\xbe" + struct.pack(">HH", 0, 44 + java_major) + b"\x00\x01"


def test_mp08_forge_display_test_none_not_client_only() -> None:
    toml_bytes = (
        b'modLoader="javafml"\n'
        b'loaderVersion="[47,)"\n'
        b'license="MIT"\n'
        b"[[mods]]\n"
        b'modId="serverlib"\n'
        b'version="1.0.0"\n'
        b'displayName="ServerLib"\n'
        b'displayTest="NONE"\n'
    )
    jar_bytes = make_jar_bytes({"META-INF/mods.toml": toml_bytes})
    meta = parse_jar_metadata(jar_bytes, preferred_server_type="forge")
    assert meta.mod_id == "serverlib"
    assert meta.is_client_only is False
    assert meta.environment == "both"

    # Explicit clientSideOnly=true MUST still be flagged client-only
    client_toml = b"clientSideOnly=true\n" + toml_bytes
    client_jar = make_jar_bytes({"META-INF/mods.toml": client_toml})
    client_meta = parse_jar_metadata(client_jar, preferred_server_type="neoforge")
    assert client_meta.is_client_only is True


def test_mp23_mrjar_bytecode_scanner_detects_java25_and_ignores_mrjar_versions() -> None:
    # Base class is Java 25 (major 69) -> MUST report 25
    j25_jar = make_jar_bytes(
        {
            "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\n",
            "com/example/Main.class": _make_classfile_bytes(25),
        }
    )
    assert detect_jar_required_java_version(j25_jar) == 25
    meta25 = parse_jar_metadata(j25_jar)
    assert meta25.required_java_version == 25

    # Valid MR-JAR: base class is Java 17, META-INF/versions/25/ has Java 25,
    # and module-info.class is Java 21 -> MUST report 17 (no false positive!)
    mr_jar = make_jar_bytes(
        {
            "META-INF/MANIFEST.MF": b"Manifest-Version: 1.0\nMulti-Release: true\n",
            "com/example/Base.class": _make_classfile_bytes(17),
            "module-info.class": _make_classfile_bytes(21),
            "META-INF/versions/25/com/example/Base.class": _make_classfile_bytes(25),
        }
    )
    assert detect_jar_required_java_version(mr_jar) == 17
