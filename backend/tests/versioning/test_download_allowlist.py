"""Rolling-window speed, stall detection, and HTTP Range resume tests."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import socket
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import CorruptedDownloadError, UntrustedDownloadHostError
from app.modules.versioning.infrastructure import download_allowlist
from app.modules.versioning.infrastructure.download_allowlist import (
    RollingSpeedTracker,
    download_modrinth_archive,
    download_verified_bytes,
    resolve_download_ip,
    validate_download_url,
)

CDN = "https://cdn.modrinth.com/data/proj/ver/archive.mrpack"
_MODULE = "app.modules.versioning.infrastructure.download_allowlist"
_PUBLIC_IP = "93.184.216.34"
_PINNED_CDN = CDN.replace("cdn.modrinth.com", _PUBLIC_IP)


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Resolve every download host to one deterministic public IP."""

    def fake_getaddrinfo(host: object, port: object = 443, *args: object, **_kwargs: object):
        _ = host, args
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (_PUBLIC_IP, int(port or 443)))]  # type: ignore[arg-type]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _sha512(data: bytes) -> str:
    return hashlib.sha512(data).hexdigest()


class _Content:
    def __init__(self, chunks: list[bytes | BaseException]) -> None:
        self._chunks = list(chunks)

    async def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        item = self._chunks.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class _Response:
    def __init__(
        self,
        status: int,
        chunks: list[bytes | BaseException] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self.content = _Content(chunks or [])

    async def __aenter__(self) -> _Response:
        return self

    async def __aexit__(self, *_args: object) -> bool:
        return False


class _Session:
    def __init__(self, responses: list[_Response]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get(self, url: str, **kwargs: Any) -> _Response:
        self.calls.append((url, kwargs))
        return self._responses.pop(0)


class _Progress:
    def __init__(self) -> None:
        self.events: list[tuple[int, int | None, str, int]] = []

    async def __call__(
        self,
        done: int,
        total: int | None,
        *,
        status: str = "downloading",
        retry_attempt: int = 0,
    ) -> None:
        self.events.append((done, total, status, retry_attempt))


@pytest.fixture
def _no_backoff_sleep(monkeypatch: pytest.MonkeyPatch):
    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", fake_sleep)
    return delays


def _archive_kwargs(body: bytes) -> dict[str, Any]:
    return {
        "expected_size": len(body),
        "expected_sha1": _sha1(body),
        "expected_sha512": _sha512(body),
        "max_bytes": len(body),
    }


def test_rolling_speed_drops_to_zero_when_transfer_stalls() -> None:
    tracker = RollingSpeedTracker(window_seconds=4.0)
    tracker.record(0.0, 0)
    tracker.record(1.0, 4000)
    tracker.record(2.0, 8000)
    assert tracker.speed_bps(2.0) == pytest.approx(4000.0)
    # No new bytes after t=2: the recent window empties and speed falls to 0
    # instead of reporting a decaying lifetime average.
    assert tracker.speed_bps(10.0) == 0.0


def test_rolling_speed_reflects_recent_throughput_only() -> None:
    tracker = RollingSpeedTracker(window_seconds=4.0)
    tracker.record(0.0, 0)
    tracker.record(10.0, 1_000_000)
    tracker.record(11.0, 1_004_000)
    # Only the last second counts: 4000 bytes in the window since the t=10 sample.
    assert tracker.speed_bps(11.0) == pytest.approx(4000.0)


@pytest.mark.asyncio
async def test_archive_resumes_with_range_after_stall(
    tmp_path: Path, _no_backoff_sleep: list[float]
) -> None:
    body = b"pack-bytes"
    session = _Session(
        [
            _Response(200, [b"pack-", TimeoutError("stalled")]),
            _Response(
                206,
                [b"bytes"],
                headers={
                    "Content-Range": f"bytes 5-{len(body) - 1}/{len(body)}",
                    "Content-Length": "5",
                },
            ),
        ]
    )
    progress = _Progress()
    destination = tmp_path / "archive.mrpack"
    await download_modrinth_archive(
        CDN, destination, client=session, on_progress=progress, **_archive_kwargs(body)
    )
    assert destination.read_bytes() == body
    assert session.calls[0][0] == _PINNED_CDN
    assert session.calls[1][1]["headers"] == {"Host": "cdn.modrinth.com", "Range": "bytes=5-"}
    assert session.calls[1][1]["server_hostname"] == "cdn.modrinth.com"
    assert ("retrying", 1) in [(e[2], e[3]) for e in progress.events]
    assert any(e[2] == "stalled" for e in progress.events)


@pytest.mark.asyncio
async def test_archive_restarts_cleanly_when_server_ignores_range(
    tmp_path: Path, _no_backoff_sleep: list[float]
) -> None:
    body = b"pack-bytes"
    session = _Session(
        [
            _Response(200, [b"pack-", TimeoutError("stalled")]),
            _Response(200, [body]),
        ]
    )
    destination = tmp_path / "archive.mrpack"
    await download_modrinth_archive(
        CDN, destination, client=session, **_archive_kwargs(body)
    )
    assert destination.read_bytes() == body
    assert session.calls[0][0] == _PINNED_CDN
    assert session.calls[1][1]["headers"] == {"Host": "cdn.modrinth.com", "Range": "bytes=5-"}
    assert session.calls[1][1]["server_hostname"] == "cdn.modrinth.com"


@pytest.mark.asyncio
async def test_archive_resume_still_enforces_hash_checks(
    tmp_path: Path, _no_backoff_sleep: list[float]
) -> None:
    body = b"pack-bytes"
    session = _Session(
        [
            _Response(200, [b"pack-", TimeoutError("stalled")]),
            _Response(
                206,
                [b"bytes"],
                headers={"Content-Range": f"bytes 5-{len(body) - 1}/{len(body)}"},
            ),
        ]
    )
    kwargs = _archive_kwargs(body)
    kwargs["expected_sha512"] = "0" * 128
    destination = tmp_path / "archive.mrpack"
    with pytest.raises(CorruptedDownloadError):
        await download_modrinth_archive(CDN, destination, client=session, **kwargs)


@pytest.mark.asyncio
async def test_archive_resume_still_enforces_host_allowlist(
    tmp_path: Path, _no_backoff_sleep: list[float]
) -> None:
    body = b"pack-bytes"
    session = _Session(
        [
            _Response(200, [b"pack-", TimeoutError("stalled")]),
            _Response(302, headers={"Location": "https://evil.example.com/archive.mrpack"}),
        ]
    )
    destination = tmp_path / "archive.mrpack"
    with pytest.raises(UntrustedDownloadHostError):
        await download_modrinth_archive(
            CDN, destination, client=session, **_archive_kwargs(body)
        )


@pytest.mark.asyncio
async def test_archive_trickle_stall_is_detected_and_resumed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = b"pack-bytes"
    real_sleep = asyncio.sleep
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)
        await real_sleep(0)

    monkeypatch.setattr(f"{_MODULE}.asyncio.sleep", fake_sleep)
    monkeypatch.setattr(f"{_MODULE}._STALL_WINDOW_SECONDS", 0.05)
    monkeypatch.setattr(f"{_MODULE}._STALL_MIN_BYTES", 10**9)

    class _TrickleContent(_Content):
        async def read(self, _size: int = -1) -> bytes:
            await real_sleep(0.01)
            return b"x"

    trickle = _Response(200)
    trickle.content = _TrickleContent([])
    session = _Session(
        [
            trickle,
            _Response(
                200,
                [body],
                headers={"Content-Length": str(len(body))},
            ),
        ]
    )
    progress = _Progress()
    destination = tmp_path / "archive.mrpack"
    await download_modrinth_archive(
        CDN, destination, client=session, on_progress=progress, **_archive_kwargs(body)
    )
    assert destination.read_bytes() == body
    assert any(e[2] == "retrying" for e in progress.events)
    assert download_allowlist is not None


def _dns_records(*ips: str) -> list[tuple[object, ...]]:
    records: list[tuple[object, ...]] = []
    for ip_text in ips:
        ip = ipaddress.ip_address(ip_text)
        if isinstance(ip, ipaddress.IPv6Address):
            records.append(
                (socket.AF_INET6, socket.SOCK_STREAM, 6, "", (ip_text, 443, 0, 0))
            )
        else:
            records.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip_text, 443)))
    return records


def _set_dns(monkeypatch: pytest.MonkeyPatch, ips: tuple[str, ...]) -> None:
    records = _dns_records(*ips)

    def fake_getaddrinfo(host: object, port: object = 443, *args: object, **_kwargs: object):
        _ = host, port, args
        return list(records)

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


def test_resolve_download_ip_accepts_mixed_public_v4_and_v6(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_dns(monkeypatch, ("93.184.216.34", "2606:4700:4700::1111"))
    assert resolve_download_ip("cdn.modrinth.com") == "93.184.216.34"
    _set_dns(monkeypatch, ("2606:4700:4700::1111", "93.184.216.34"))
    assert resolve_download_ip("cdn.modrinth.com") == "2606:4700:4700::1111"
    _set_dns(monkeypatch, ("::ffff:93.184.216.34",))
    assert resolve_download_ip("cdn.modrinth.com") == "::ffff:93.184.216.34"


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "169.254.169.254",
        "100.64.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "224.0.0.1",
        "240.0.0.1",
        "198.51.100.1",
        "fe80::1",
        "fd00::1",
        "ff02::1",
        "::1",
        "::ffff:10.0.0.1",
        "2001:db8::1",
    ],
)
def test_resolve_download_ip_rejects_mixed_non_public_records(
    monkeypatch: pytest.MonkeyPatch, bad_ip: str
) -> None:
    _set_dns(monkeypatch, ("93.184.216.34", bad_ip))
    with pytest.raises(UntrustedDownloadHostError):
        resolve_download_ip("mirror.example.com")


def test_resolve_download_ip_rejects_empty_and_failed_dns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_dns(monkeypatch, ())
    with pytest.raises(UntrustedDownloadHostError) as empty_exc:
        resolve_download_ip("mirror.example.com")
    assert empty_exc.value.reason == "dns_empty"

    def failing_getaddrinfo(*_args: object, **_kwargs: object) -> list[object]:
        raise socket.gaierror("name resolution failed")

    monkeypatch.setattr(socket, "getaddrinfo", failing_getaddrinfo)
    with pytest.raises(UntrustedDownloadHostError) as failed_exc:
        resolve_download_ip("mirror.example.com")
    assert failed_exc.value.reason == "dns_resolution_failed"


def test_settings_reject_mixed_private_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import ValidationError

    from app.api.v1.schemas.modpacks_upgrades import ServerP55SettingsUpdateRequest

    _set_dns(monkeypatch, ("93.184.216.34", "::1"))
    with pytest.raises(ValidationError, match="download_host_allowlist"):
        ServerP55SettingsUpdateRequest(download_host_allowlist=["mirror.example.com"])

def test_validate_download_url_resolves_extra_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_dns(monkeypatch, ("93.184.216.34", "2606:4700:4700::1111"))
    validated = validate_download_url(
        "https://mirror.example.com/file.bin",
        extra_allowed_hosts=["mirror.example.com"],
    )
    assert validated.host == "mirror.example.com"

    _set_dns(monkeypatch, ("93.184.216.34", "169.254.169.254"))
    with pytest.raises(UntrustedDownloadHostError):
        validate_download_url(
            "https://mirror.example.com/file.bin",
            extra_allowed_hosts=["mirror.example.com"],
        )


@pytest.mark.asyncio
async def test_download_redirect_to_extra_host_is_pinned_with_host_and_sni() -> None:
    body = b"redirected-bytes"
    session = _Session(
        [
            _Response(302, headers={"Location": "https://mirror.example.com/final.bin"}),
            _Response(200, [body]),
        ]
    )
    data, result = await download_verified_bytes(
        "https://mirror.example.com/file.bin",
        expected_sha256=hashlib.sha256(body).hexdigest(),
        extra_allowed_hosts=["mirror.example.com"],
        client=session,  # type: ignore[arg-type]
    )
    assert data == body
    assert result.final_url == "https://mirror.example.com/final.bin"
    assert result.redirect_count == 1
    assert [call[0] for call in session.calls] == [
        f"https://{_PUBLIC_IP}/file.bin",
        f"https://{_PUBLIC_IP}/final.bin",
    ]
    for _url, kwargs in session.calls:
        assert kwargs["headers"] == {"Host": "mirror.example.com"}
        assert kwargs["server_hostname"] == "mirror.example.com"
        assert kwargs["allow_redirects"] is False


@pytest.mark.asyncio
async def test_download_rebinding_on_redirect_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def rebinding_dns(host: object, port: object = 443, *_args: object, **_kwargs: object):
        _ = port
        calls.append(str(host))
        if len(calls) == 1:
            return _dns_records("93.184.216.34")
        return _dns_records("10.0.0.1")

    monkeypatch.setattr(socket, "getaddrinfo", rebinding_dns)
    body = b"never-delivered"
    session = _Session(
        [
            _Response(302, headers={"Location": "https://mirror.example.com/final.bin"}),
            _Response(200, [body]),
        ]
    )
    with pytest.raises(UntrustedDownloadHostError) as exc:
        await download_verified_bytes(
            "https://mirror.example.com/file.bin",
            extra_allowed_hosts=["mirror.example.com"],
            client=session,  # type: ignore[arg-type]
        )
    assert exc.value.reason == "non_public_address"
    assert len(session.calls) == 1
    assert session.calls[0][0] == f"https://{_PUBLIC_IP}/file.bin"
