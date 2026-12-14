"""Exercise staged pack artwork through install and the server read API."""

from __future__ import annotations

import base64
import io
import json
import subprocess
import zipfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from app.api.v1.routers import modpacks_upgrades
from app.modules.plugin.infrastructure.providers.base import PluginFile, PluginVersionInfo
from app.modules.plugin.infrastructure.providers.modrinth import (
    ModrinthProjectMeta,
    ModrinthProvider,
)
from app.modules.versioning.domain.lockfile import (
    EnvServer,
    LoaderRef,
    LockfileFile,
    LockfileV21,
    Origin,
)
from app.modules.versioning.infrastructure import modpack_icons
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import GitRepositoryService
from tests.versioning.test_upgrades import (
    _POSIX_ONLY,
    ADV_SERVER_ID,
    SIMPLE_SERVER_ID,
    _cf_manifest,
    _make_mrpack_bytes,
)
from tests.versioning.test_upgrades import p55_api as upgrade_api_fixture

p55_api = upgrade_api_fixture
pytestmark = _POSIX_ONLY

_SIMPLE = f"/api/v1/servers/{SIMPLE_SERVER_ID}"
_ADVANCED = f"/api/v1/servers/{ADV_SERVER_ID}"
_ICON = "server-icon.png"


def _image(fmt: str = "PNG") -> bytes:
    output = io.BytesIO()
    with Image.new("RGB", (128, 96), (40, 90, 200)) as image:
        image.save(output, format=fmt)
    return output.getvalue()


def _assert_icon(image_bytes: bytes) -> None:
    with Image.open(io.BytesIO(image_bytes)) as image:
        assert image.format == "PNG"
        assert image.size == (64, 64)
        assert image.getpixel((32, 32))[2] >= 190
        assert image.getpixel((32, 0))[3] == 0


def _with_member(member: str | None, payload: bytes) -> bytes:
    archive = io.BytesIO(_make_mrpack_bytes())
    if member is not None:
        with zipfile.ZipFile(archive, "a") as pack:
            pack.writestr(member, payload)
    return archive.getvalue()


async def _install_upload(
    api: Any, archive: bytes, *, filename: str = "pack.mrpack", branch: str | None = None
) -> dict[str, Any]:
    base = _ADVANCED if branch else _SIMPLE
    await api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")
    inspected = await api.client.post(
        f"{base}/modpacks/inspect",
        headers=api.headers,
        files={"file": (filename, archive, "application/zip")},
        data={"branch": branch} if branch else None,
    )
    assert inspected.status_code == 200, inspected.text
    body = {"staged_pack_id": inspected.json()["staged_pack_id"]}
    if branch:
        body["branch"] = branch
    installed = await api.client.post(f"{base}/modpacks/install", headers=api.headers, json=body)
    assert installed.status_code == 200, installed.text
    assert installed.json()["status"] == "confirmed"
    return installed.json()


async def _read_icon(api: Any, base: str, *, branch: str | None = None) -> bytes | None:
    detail = await api.client.get(
        base, headers=api.headers, params={"branch": branch} if branch else None
    )
    assert detail.status_code == 200, detail.text
    url = detail.json()["icon_data_url"]
    if url is None:
        return None
    assert url.startswith("data:image/png;base64,")
    return base64.b64decode(url.removeprefix("data:image/png;base64,"), validate=True)


@pytest.mark.parametrize("member", ("Icon.PNG", "SERVER-ICON.PNG", "Overrides/Server-Icon.PNG"))
async def test_install_mrpack_icon(p55_api: Any, member: str) -> None:
    await _install_upload(p55_api, _with_member(member, _image()))

    installed = (p55_api.simple_root / _ICON).read_bytes()
    _assert_icon(installed)
    assert await _read_icon(p55_api, _SIMPLE) == installed


@pytest.mark.parametrize("kind", ("missing", "invalid", "oversized"))
async def test_install_without_usable_icon(p55_api: Any, kind: str) -> None:
    member = "overrides/server-icon.png" if kind != "missing" else None
    payload = (
        b"x" * (modpack_icons.MAX_PACK_ICON_BYTES + 1)
        if kind == "oversized"
        else b"\x89PNG\r\n\x1a\nnot-an-image"
    )
    await _install_upload(p55_api, _with_member(member, payload))

    assert not (p55_api.simple_root / _ICON).exists()
    assert await _read_icon(p55_api, _SIMPLE) is None


async def test_install_curseforge_icon(p55_api: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONX_CURSEFORGE_API_KEY", "offline-test-key")
    output = io.BytesIO()
    manifest = _cf_manifest(mc="1.20.4", loaders=("fabric-0.16.0",), files=())
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("overrides/Server-Icon.PNG", _image())
    await _install_upload(p55_api, output.getvalue(), filename="pack.zip")

    _assert_icon((p55_api.simple_root / _ICON).read_bytes())


@pytest.mark.parametrize("trusted", (True, False), ids=("cdn", "untrusted"))
async def test_install_modrinth_project_icon(
    p55_api: Any, monkeypatch: pytest.MonkeyPatch, trusted: bool
) -> None:
    archive = _make_mrpack_bytes()
    await p55_api.lec_builder.ensure_lec("fabric/1.20.4/0.16.0/1.0.1")
    icon_url = (
        "https://cdn.modrinth.com/data/icon-pack/project-icon.jpg"
        if trusted
        else "https://127.0.0.1/project-icon.jpg"
    )
    version = PluginVersionInfo(
        version_id="icon-pack-version",
        project_id="icon-pack",
        name="Example Pack",
        version_number="1.0.0",
        files=[
            PluginFile(
                url="https://cdn.modrinth.com/data/icon-pack/versions/1.0/pack.mrpack",
                filename="pack.mrpack",
                size_bytes=len(archive),
                primary=True,
            )
        ],
    )
    monkeypatch.setattr(ModrinthProvider, "get_version", AsyncMock(return_value=version))

    async def stage_archive(_url: str, path: Path, **_options: Any) -> None:
        path.write_bytes(archive)

    monkeypatch.setattr(modpacks_upgrades, "download_modrinth_archive", stage_archive)
    project = ModrinthProjectMeta(
        project_id="icon-pack",
        slug="icon-pack",
        title="Example Pack",
        project_type="modpack",
        client_side="optional",
        server_side="required",
        loaders=("fabric",),
        game_versions=("1.20.4",),
        icon_url=icon_url,
    )
    monkeypatch.setattr(
        ModrinthProvider,
        "get_projects_by_ids",
        AsyncMock(return_value={project.project_id: project}),
    )
    if trusted:
        monkeypatch.setattr(
            modpack_icons, "download_verified_bytes", AsyncMock(return_value=(_image("JPEG"), None))
        )

    inspected = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/inspect",
        headers=p55_api.headers,
        files={"modrinth_version_id": (None, version.version_id)},
    )
    assert inspected.status_code == 200, inspected.text
    staged_id = inspected.json()["staged_pack_id"]
    staged = await p55_api.upgrade_service._upgrade_repo.get(staged_id)
    assert staged is not None and staged.plan_json["modrinth_icon_url"] == icon_url
    assert not (p55_api.simple_root / _ICON).exists()
    installed = await p55_api.client.post(
        f"{_SIMPLE}/modpacks/install",
        headers=p55_api.headers,
        json={"staged_pack_id": staged_id},
    )
    assert installed.status_code == 200, installed.text
    assert installed.json()["status"] == "confirmed"

    if trusted:
        icon = (p55_api.simple_root / _ICON).read_bytes()
        _assert_icon(icon)
        assert await _read_icon(p55_api, _SIMPLE) == icon
    else:
        assert not (p55_api.simple_root / _ICON).exists()
        assert await _read_icon(p55_api, _SIMPLE) is None


async def test_advanced_branch_install_commits_and_reads_icon(p55_api: Any) -> None:
    root = p55_api.adv_root
    initial_jar = (root / "server.jar").read_bytes()
    jar_sha = p55_api.cas.put_bytes(initial_jar)
    initial_lockfile = LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="fabric", version="0.16.0"),
        base_overrides={},
        files=(
            LockfileFile(
                path="server.jar",
                sha256=jar_sha,
                size=len(initial_jar),
                optional=False,
                env_server=EnvServer.REQUIRED,
                origin=Origin.USER,
            ),
        ),
    )
    GitRepositoryService(p55_api.layout).initialize(ADV_SERVER_ID, root, initial_lockfile)
    branches = GitBranchService(p55_api.layout)
    working = branches.create_branch(ADV_SERVER_ID, root, "pack-artwork", start_point="main")
    assert working.worktree_path is not None

    await _install_upload(p55_api, _with_member("icon.png", _image()), branch="pack-artwork")

    committed = subprocess.check_output(["git", "show", f"HEAD:{_ICON}"], cwd=working.worktree_path)
    _assert_icon(committed)
    assert await _read_icon(p55_api, _ADVANCED, branch="pack-artwork") == committed
    assert not (root / _ICON).exists()
    assert await _read_icon(p55_api, _ADVANCED, branch="main") is None
