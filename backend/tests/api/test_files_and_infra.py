"""server.properties redaction over real files, plus nginx/contracts checks."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.v1.routers.files import _redact_properties, _restore_properties
from tests.helpers import open_test_client, seed_admin_header, seed_server

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SECRET = "s3cr3t-rcon-value"


def test_redact_restore_preserves_crlf_and_continuations(tmp_path: Path) -> None:
    target = tmp_path / "server.properties"
    original = (
        b"# comment\r\n"
        b"motd=Hello \\\r\n  World\r\n"
        b"rcon.password=" + _SECRET.encode() + b"\r\n"
        b"server-port=25565\r\n"
    )
    target.write_bytes(original)

    redacted = _redact_properties(target, original)
    assert _SECRET.encode() not in redacted
    assert b"rcon.password=[REDACTED]\r\n" in redacted
    assert b"\r\n" in redacted
    assert b"motd=Hello" in redacted

    edited = redacted.replace(b"motd=Hello", b"motd=Changed")
    restored = _restore_properties(target, edited)
    assert restored == original.replace(b"motd=Hello", b"motd=Changed")

    # Non-properties files are untouched.
    other = tmp_path / "notes.txt"
    other.write_bytes(original)
    assert _redact_properties(other, original) == original

    # Placeholder with no stored secret cannot be saved.
    missing = tmp_path / "sub" / "server.properties"
    with pytest.raises(HTTPException) as exc:
        _restore_properties(missing, b"rcon.password=[REDACTED]\n")
    assert exc.value.status_code == 409


def test_redact_restore_handles_trailing_dot_space_names_and_surrogate_escapes(
    tmp_path: Path,
) -> None:
    payload = (
        b"\\ud800=ignored\n"
        b"rcon.password=" + _SECRET.encode() + b"\n"
    )
    for alias in ("server.properties.", "SERVER.PROPERTIES ", "server.properties. "):
        alias_path = tmp_path / alias
        alias_path.write_bytes(payload)
        redacted = _redact_properties(alias_path, payload)
        assert _SECRET.encode() not in redacted
        assert b"rcon.password=[REDACTED]\n" in redacted
        assert _restore_properties(alias_path, redacted) == payload


@pytest.mark.asyncio
async def test_real_files_read_download_save_redaction_preserves_crlf(
    tmp_path: Path,
) -> None:
    root = tmp_path / "srv-redact"
    root.mkdir()
    disk = (
        "motd=Hello\r\n"
        f"rcon.password={_SECRET}\r\n"
        "server-port=25565\r\n"
        "enable-rcon=true\r\n"
    ).encode()
    (root / "server.properties").write_bytes(disk)
    await seed_server("srv-redact", "Redact", root)
    admin_h = await seed_admin_header()

    async with open_test_client() as client:
        read = await client.get(
            "/api/v1/servers/srv-redact/files/content",
            params={"path": "server.properties"},
            headers=admin_h,
        )
        assert read.status_code == 200, read.text
        content = read.json()["content"]
        assert _SECRET not in content
        assert "rcon.password=[REDACTED]" in content
        assert "\r\n" in content
        assert "motd=Hello" in content

        download = await client.get(
            "/api/v1/servers/srv-redact/files/download",
            params={"path": "server.properties"},
            headers=admin_h,
        )
        assert download.status_code == 200
        assert _SECRET.encode() not in download.content
        assert b"rcon.password=[REDACTED]" in download.content
        assert b"\r\n" in download.content

        edited = content.replace("motd=Hello", "motd=Changed")
        saved = await client.put(
            "/api/v1/servers/srv-redact/files/content",
            params={"path": "server.properties"},
            json={"content": edited},
            headers=admin_h,
        )
        assert saved.status_code == 200, saved.text
        assert _SECRET not in saved.json()["content"]
        assert "rcon.password=[REDACTED]" in saved.json()["content"]

        on_disk = (root / "server.properties").read_bytes()
        assert on_disk == disk.replace(b"motd=Hello", b"motd=Changed")
        assert f"rcon.password={_SECRET}\r\n".encode() in on_disk

        # Uploading the redacted form also restores the disk secret.
        upload_body = edited.replace("motd=Changed", "motd=Uploaded")
        upload = await client.post(
            "/api/v1/servers/srv-redact/files/upload",
            params={"path": ""},
            files={
                "file": (
                    "server.properties",
                    io.BytesIO(upload_body.encode()),
                    "text/plain",
                )
            },
            headers=admin_h,
        )
        assert upload.status_code == 201, upload.text
        uploaded_disk = (root / "server.properties").read_bytes()
        assert b"motd=Uploaded" in uploaded_disk
        assert f"rcon.password={_SECRET}\r\n".encode() in uploaded_disk
        assert b"[REDACTED]" not in uploaded_disk


def test_nginx_strips_cf_stamps_scheme_and_documents_outer_tls() -> None:
    text = (_REPO_ROOT / "frontend" / "nginx.conf").read_text(encoding="utf-8")
    assert "$forwarded_proto" not in text
    assert "$http_x_forwarded_proto" not in text
    assert text.count("proxy_set_header X-Forwarded-Proto $scheme;") >= 2
    assert text.count('proxy_set_header CF-Connecting-IP "";') >= 2
    assert "outer TLS proxy" in text
    # Every forwarded-proto assignment uses the local scheme, never a header.
    for line in text.splitlines():
        if "X-Forwarded-Proto" in line and "proxy_set_header" in line:
            assert line.strip().endswith("$scheme;"), line


def test_permissions_contract_notes_redaction() -> None:
    text = (_REPO_ROOT / "contracts" / "permissions.yaml").read_text(encoding="utf-8")
    assert "server.properties read redacts rcon.password" in text
    assert "server.properties download redacts rcon.password" in text
