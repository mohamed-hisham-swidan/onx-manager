"""Rolling-window speed, stall detection, and HTTP Range resume tests."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import pytest

from app.core.exceptions import CorruptedDownloadError, UntrustedDownloadHostError
from app.modules.versioning.infrastructure import download_allowlist
from app.modules.versioning.infrastructure.download_allowlist import (
    RollingSpeedTracker,
    download_modrinth_archive,
)

CDN = "https://cdn.modrinth.com/data/proj/ver/archive.mrpack"
_MODULE = "app.modules.versioning.infrastructure.download_allowlist"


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
    assert session.calls[1][1]["headers"] == {"Range": "bytes=5-"}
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
    assert session.calls[1][1]["headers"] == {"Range": "bytes=5-"}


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
