from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.exceptions import InvalidJarError
from app.core.host_state import ensure_host_state_layout
from app.core.persistence.db import database
from app.core.security import generate_api_key, hash_api_key, hash_password
from app.modules.auth.infrastructure.models import ApiKeyModel, RoleModel, UserModel, UserRoleModel
from app.modules.plugin.infrastructure.jar_metadata_parser import (
    parse_jar_metadata,
    parse_jar_version,
    validate_addon_jar,
)
from app.modules.server.application.services.jar_service import validate_jar
from app.modules.server.infrastructure.models import ServerModel
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21, parse_lockfile
from app.modules.versioning.infrastructure.artifact_cas import ArtifactCas
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from tests.helpers import build_test_app

TEST_JAR_DIGEST = "8de459b662d5598687fa177e6962ea98782a210ee4be17cf49f3e49830509618"


def _make_jar_bytes(files: dict[str, str | bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content.encode("utf-8") if isinstance(content, str) else content)
    return buf.getvalue()


def _write_jar(path: Path, files: dict[str, str | bytes]) -> None:
    path.write_bytes(_make_jar_bytes(files))


def _make_dummy_jar(path: Path, content: bytes = b"dummy content") -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("META-INF/MANIFEST.MF", "Manifest-Version: 1.0\n")
        zf.writestr("payload.dat", content * 100 + b"0" * (1024 * 1024 + 1024))
    data = path.read_bytes()
    assert len(data) >= 1048576
    validate_jar(str(path))
    return data


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class TestJarMetadataParser:
    @pytest.mark.parametrize(
        ("files", "expected_version"),
        [
            ({"plugin.yml": "name: TestPlugin\nversion: 1.4.2\n"}, "1.4.2"),
            ({"paper-plugin.yml": "name: PaperPlugin\nversion: 2.0.0-rc1\n"}, "2.0.0-rc1"),
            ({"fabric.mod.json": '{"id": "test", "version": "0.15.0+1.20"}'}, "0.15.0+1.20"),
            ({"quilt.mod.json": '{"id": "quilt_test", "version": "1.0.1"}'}, "1.0.1"),
            ({"META-INF/mods.toml": '[[mods]]\nmodId = "testmod"\nversion = "2.1.0"\n'}, "2.1.0"),
            (
                {
                    "META-INF/mods.toml": (
                        '[[mods]]\nmodId = "testmod"\nversion = "${file.jarVersion}"\n'
                    ),
                    "META-INF/MANIFEST.MF": (
                        "Manifest-Version: 1.0\nImplementation-Version: 3.4.5\n"
                    ),
                },
                "3.4.5",
            ),
            (
                {"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\nImplementation-Version: 5.6.7\n"},
                "5.6.7",
            ),
            ({"mcmod.info": '[{"modid": "legacy", "version": "1.7.10-1.0"}]'}, "1.7.10-1.0"),
            ({"some_other_file.txt": "hello"}, None),
        ],
    )
    def test_parse_jar_version_descriptors(
        self, tmp_path: Path, files: dict[str, str], expected_version: str | None
    ) -> None:
        jar = tmp_path / "test.jar"
        _write_jar(jar, files)
        assert parse_jar_version(str(jar)) == expected_version

    def test_corrupted_jar_handling(self, tmp_path: Path) -> None:
        bad_jar = tmp_path / "corrupt.jar"
        bad_jar.write_bytes(b"not a real zip file")
        assert parse_jar_version(str(bad_jar)) is None
        with pytest.raises(InvalidJarError):
            parse_jar_metadata(str(bad_jar))
        with pytest.raises(InvalidJarError):
            parse_jar_metadata(b"raw non-zip bytes")

    def test_parse_fabric_forge_and_neoforge_metadata(self, tmp_path: Path) -> None:
        fab = tmp_path / "sodium.jar"
        _write_jar(
            fab,
            {
                "fabric.mod.json": (
                    '{"id": "sodium", "name": "Sodium", "version": "0.5.8", '
                    '"environment": "client", "authors": ["jellysquid3"], '
                    '"contact": {"homepage": "https://modrinth.com/mod/sodium"}, '
                    '"depends": {"fabricloader": ">=0.15.0", "minecraft": "~1.20.4"}}'
                )
            },
        )
        fab_meta = parse_jar_metadata(str(fab))
        assert fab_meta.mod_id == "sodium"
        assert fab_meta.loader == "fabric"
        assert fab_meta.is_client_only is True
        assert fab_meta.warning and "Client-only mod detected" in fab_meta.warning
        assert {"fabricloader", "minecraft"}.issubset(fab_meta.dependencies)

        forge = tmp_path / "jei.jar"
        _write_jar(
            forge,
            {
                "META-INF/mods.toml": (
                    '[[mods]]\nmodId = "jei"\ndisplayName = "Just Enough Items"\n'
                    'version = "15.3.0.4"\nauthors = "mezz"\n'
                    'displayURL = "https://curseforge.com/minecraft/mc-mods/jei"\n'
                    '[[dependencies.jei]]\nmodId = "forge"\nmandatory = true\n'
                )
            },
        )
        forge_meta = parse_jar_metadata(str(forge))
        assert forge_meta.mod_id == "jei" and forge_meta.loader == "forge"
        assert "forge" in forge_meta.dependencies

        neo = tmp_path / "neo.jar"
        _write_jar(
            neo,
            {
                "META-INF/neoforge.mods.toml": (
                    '[[mods]]\nmodId = "neomod"\ndisplayName = "Neo Mod"\n'
                    'version = "1.0.0"\nclientSideOnly = true\n'
                )
            },
        )
        neo_meta = parse_jar_metadata(str(neo))
        assert neo_meta.loader == "neoforge" and neo_meta.is_client_only is True

    def test_universal_multiloader_quilt_and_paper_deps(self, tmp_path: Path) -> None:
        univ = tmp_path / "universal.jar"
        _write_jar(
            univ,
            {
                "fabric.mod.json": '{"id": "chunky", "name": "Chunky", "version": "1.4.0"}',
                "plugin.yml": (
                    "name: Chunky\nversion: 1.4.0\nmain: org.popcraft.chunky.ChunkyBukkit\n"
                ),
            },
        )
        assert parse_jar_metadata(str(univ)).loader == "fabric"
        assert parse_jar_metadata(str(univ), preferred_server_type="paper").loader == "bukkit"

        proxy_bytes = _make_jar_bytes(
            {
                "plugin.yml": "name: UniversalPlugin\nversion: 1.0.0\n",
                "velocity-plugin.json": json.dumps(
                    {"id": "universal", "name": "UniversalPlugin", "version": "1.0.0"}
                ),
            }
        )
        assert (
            validate_addon_jar("Universal.jar", proxy_bytes, server_type="velocity").loader
            == "velocity"
        )

        mod_bytes = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps({"id": "mymod", "name": "MyMod", "version": "1.0.0"}),
                "META-INF/neoforge.mods.toml": (
                    '[[mods]]\nmodId="mymod"\nversion="1.0.0"\ndisplayName="MyMod"\n'
                ),
            }
        )
        assert (
            validate_addon_jar("MyMod.jar", mod_bytes, server_type="neoforge").loader == "neoforge"
        )

        quilt_bytes = _make_jar_bytes(
            {
                "quilt.mod.json": json.dumps(
                    {
                        "schema_version": 1,
                        "quilt_loader": {
                            "id": "qmod",
                            "version": "2.0.0",
                            "metadata": {"name": "QuiltMod"},
                        },
                    }
                )
            }
        )
        meta_q = validate_addon_jar("QuiltMod.jar", quilt_bytes, server_type="quilt")
        assert meta_q.loader == "quilt" and meta_q.mod_id == "qmod"

        paper_bytes = _make_jar_bytes(
            {
                "paper-plugin.yml": (
                    "name: PaperPlugin\nversion: 1.0.0\n"
                    "dependencies:\n  server:\n    Vault:\n      required: true\n"
                    "    OptDep:\n      required: false\n"
                )
            }
        )
        assert validate_addon_jar(
            "PaperPlugin.jar", paper_bytes, server_type="paper"
        ).dependencies == ["Vault"]

    def test_library_mods_with_client_only_entrypoints_are_not_flagged_client_only(
        self,
    ) -> None:
        # cloth-config omits "environment" and declares client/modmenu entrypoints
        cloth_jar = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "cloth-config",
                        "name": "Cloth Config v20",
                        "version": "26.2.155",
                        "entrypoints": {
                            "client": ["me.shedaniel.cloth.Client"],
                            "modmenu": ["me.shedaniel.cloth.MM"],
                        },
                    }
                )
            }
        )
        cloth_meta = parse_jar_metadata(cloth_jar, preferred_server_type="fabric")
        assert cloth_meta.mod_id == "cloth-config"
        assert cloth_meta.is_client_only is False

        # yet_another_config_lib_v3 declares environment "*" and only a client entrypoint
        yacl_jar = _make_jar_bytes(
            {
                "fabric.mod.json": json.dumps(
                    {
                        "id": "yet_another_config_lib_v3",
                        "name": "YetAnotherConfigLib",
                        "version": "3.9.7",
                        "environment": "*",
                        "entrypoints": {"client": ["dev.isxander.yacl3.Client"]},
                    }
                )
            }
        )
        yacl_meta = parse_jar_metadata(yacl_jar, preferred_server_type="fabric")
        assert yacl_meta.mod_id == "yet_another_config_lib_v3"
        assert yacl_meta.is_client_only is False

        # Offline fallback catches known client-only / LAN-sharing mods
        for mod_id in ("e4mc", "zoomify", "controlify", "essential", "essential-container"):
            jar = _make_jar_bytes(
                {
                    "fabric.mod.json": json.dumps(
                        {"id": mod_id, "name": mod_id, "version": "1.0.0", "environment": "*"}
                    )
                }
            )
            assert parse_jar_metadata(jar, preferred_server_type="fabric").is_client_only is True


async def _seed_admin_header() -> dict[str, str]:
    raw_key = generate_api_key()
    async with database._session_factory() as session:
        session.add(
            RoleModel(
                id="r-jar-admin",
                name="admin",
                description="Admin",
                permissions='["admin:full"]',
            )
        )
        session.add(
            UserModel(
                id="u-jar-admin",
                username="jaradmin",
                email="jaradmin@test.local",
                password_hash=hash_password("AdminPass123!"),
                display_name="Jar Admin",
                is_active=True,
                all_servers_access=True,
            )
        )
        await session.flush()
        session.add(UserRoleModel(user_id="u-jar-admin", role_id="r-jar-admin"))
        session.add(
            ApiKeyModel(
                id="ak-jar-admin",
                user_id="u-jar-admin",
                name="jar-admin-key",
                prefix=raw_key[:8],
                key_hash=hash_api_key(raw_key),
                permissions="admin:full",
                is_revoked=False,
            )
        )
        await session.commit()
    return {"Authorization": f"Bearer {raw_key}"}


async def _seed_server(server_id: str, root: Path, *, mode: str = "simple") -> None:
    async with database._session_factory() as session:
        session.add(
            ServerModel(
                id=server_id,
                name="Plugin Upload Test Server",
                server_type="paper",
                minecraft_version="1.20.4",
                status="STOPPED",
                root_path=str(root),
                working_directory=".",
                startup_jar="server.jar",
                deployment_host="127.0.0.1",
                port=25565,
                java_args="-Xmx1G",
                mode=mode,
            )
        )
        await session.commit()


class TestPluginJarUploadAPI:
    async def test_simple_plugin_upload_validates_descriptors_and_rejects_bad_jars(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        app, _, _, _ = build_test_app()

        root = tmp_path / "simple-jar-srv"
        root.mkdir(parents=True)
        await _seed_server("srv-simple-jar", root, mode="simple")
        header = await _seed_admin_header()

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for fname, payload in (
                ("not-a-jar.txt", b"hello"),
                ("fake.jar", b"plain text not zip"),
                (
                    "nodesc.jar",
                    _make_jar_bytes({"META-INF/MANIFEST.MF": "Manifest-Version: 1.0\n"}),
                ),
                (
                    "velocity.jar",
                    _make_jar_bytes(
                        {
                            "velocity-plugin.json": json.dumps(
                                {"id": "vel", "name": "Vel", "version": "3.1.0"}
                            )
                        }
                    ),
                ),
            ):
                resp = await client.post(
                    "/api/v1/servers/srv-simple-jar/plugins/upload",
                    files={"file": (fname, io.BytesIO(payload), "application/java-archive")},
                    headers=header,
                )
                assert resp.status_code == 422
                assert resp.json()["code"] == "INVALID_PLUGIN_JAR"
                assert not (root / "plugins" / fname).exists()

            for fname, files, expected_loader in (
                (
                    "bukkit-plugin.jar",
                    {"plugin.yml": "name: BukkitTest\nversion: 1.0.0\nmain: com.example.Main\n"},
                    "bukkit",
                ),
                (
                    "paper-plugin.jar",
                    {
                        "paper-plugin.yml": (
                            "name: PaperTest\nversion: 2.0.0\nmain: com.example.Paper\n"
                        )
                    },
                    "paper",
                ),
            ):
                ok_resp = await client.post(
                    "/api/v1/servers/srv-simple-jar/plugins/upload",
                    files={
                        "file": (
                            fname,
                            io.BytesIO(_make_jar_bytes(files)),
                            "application/java-archive",
                        )
                    },
                    headers=header,
                )
                assert ok_resp.status_code == 201
                assert ok_resp.json()["loader"] == expected_loader
                assert (root / "plugins" / fname).is_file()

    @pytest.mark.skipif(os.name != "posix", reason="POSIX-only Git branch/worktree API tests")
    async def test_advanced_branch_plugin_upload_validates_and_ingests_to_cas(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
        monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
        app, _, _, _ = build_test_app()

        root = tmp_path / "adv-jar-srv"
        root.mkdir(parents=True)
        (root / "server.properties").write_text("motd=Hello\nserver-port=25565\n", encoding="utf-8")
        await _seed_server("srv-adv-jar", root, mode="advanced")

        layout = ensure_host_state_layout()
        lockfile = LockfileV21(
            format=2,
            mc="1.20.4",
            loader=LoaderRef(id="paper", version="499"),
            base_overrides={},
            files=(),
        )
        GitRepositoryService(layout).initialize("srv-adv-jar", root, lockfile)
        GitBranchService(layout).create_branch("srv-adv-jar", root, "dev")
        header = await _seed_admin_header()

        valid_jar = _make_jar_bytes(
            {"paper-plugin.yml": "name: BranchPaperPlugin\nversion: 1.2.3\nmain: com.ex.Main\n"}
        )
        bad_jar = _make_jar_bytes({"readme.txt": "not a plugin"})

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            main_resp = await client.post(
                "/api/v1/servers/srv-adv-jar/plugins/upload",
                params={"branch": "main"},
                files={
                    "file": (
                        "BranchPaperPlugin.jar",
                        io.BytesIO(valid_jar),
                        "application/java-archive",
                    )
                },
                headers=header,
            )
            assert main_resp.status_code == 409

            bad_resp = await client.post(
                "/api/v1/servers/srv-adv-jar/plugins/upload",
                params={"branch": "dev"},
                files={"file": ("Invalid.jar", io.BytesIO(bad_jar), "application/java-archive")},
                headers=header,
            )
            assert bad_resp.status_code == 422
            dev_lock_path = root / ".onx" / "worktrees" / "dev" / "onx-jars.lock.json"
            assert len(parse_lockfile(dev_lock_path.read_bytes()).files) == 0

            ok_resp = await client.post(
                "/api/v1/servers/srv-adv-jar/plugins/upload",
                params={"branch": "dev"},
                files={
                    "file": (
                        "BranchPaperPlugin.jar",
                        io.BytesIO(valid_jar),
                        "application/java-archive",
                    )
                },
                headers=header,
            )
            assert ok_resp.status_code == 201
            payload = ok_resp.json()
            assert payload["name"] == "BranchPaperPlugin"
            assert payload["loader"] == "paper"
            assert ArtifactCas(layout.cas).has(payload["checksum"])
            assert [f.path for f in parse_lockfile(dev_lock_path.read_bytes()).files] == [
                "plugins/BranchPaperPlugin.jar"
            ]
            assert not (root / "plugins" / "BranchPaperPlugin.jar").exists()
