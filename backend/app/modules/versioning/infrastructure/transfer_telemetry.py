"""Aggregate streamed and cached modpack files into throttled step updates."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from time import monotonic

from app.modules.versioning.infrastructure.modpack_parser import InstallPlanFile

TransferProgress = Callable[[float, dict[str, object]], Awaitable[None]]
TransferCheckpoint = Callable[[], Awaitable[None]]


class TransferTelemetry:
    def __init__(
        self,
        files: Iterable[InstallPlanFile],
        *,
        on_progress: TransferProgress,
        checkpoint: TransferCheckpoint | None = None,
    ) -> None:
        self._sizes = {file.path: file.size for file in files}
        self._bytes_total = sum(self._sizes.values())
        self._on_progress = on_progress
        self._checkpoint = checkpoint
        self._file_bytes: dict[str, int] = {}
        self._bytes_done = 0
        self._network_bytes = 0
        self._reported_network_bytes = 0
        self._completed_files = 0
        self._cached_files = 0
        self._current_file: str | None = None
        self._last_report: float | None = None
        self._network_start: float | None = None
        self._lock = asyncio.Lock()

    async def checkpoint(self) -> None:
        """Check cancellation; raise CancelledError to unwind the HTTP stream."""
        if self._checkpoint is not None:
            await self._checkpoint()

    def byte_callback(self, path: str) -> Callable[[int, int | None], Awaitable[None]]:
        """Create a byte callback for one mirror attempt."""
        attempt_bytes = 0
        if self._network_start is None:
            self._network_start = monotonic()

        async def report(size: int, _total: int | None) -> None:
            nonlocal attempt_bytes
            await self.checkpoint()
            self._network_bytes += max(0, size - attempt_bytes)
            attempt_bytes = max(size, attempt_bytes)
            self._record_bytes(path, size)
            self._current_file = path
            await self._emit()

        return report

    def _record_bytes(self, path: str, size: int) -> None:
        # A mirror retry starts at zero; don't count the same logical bytes twice.
        previous = self._file_bytes.get(path, 0)
        size = min(size, self._sizes[path])
        if size > previous:
            self._file_bytes[path] = size
            self._bytes_done += size - previous

    async def complete(self, path: str, size: int, *, cached: bool = False) -> None:
        await self.checkpoint()
        self._record_bytes(path, size)
        self._completed_files += 1
        self._cached_files += int(cached)
        self._current_file = path
        await self._emit()

    async def start(self) -> None:
        await self.checkpoint()
        await self._emit(force=True)

    async def finish(self) -> None:
        await self.checkpoint()
        self._current_file = None
        await self._emit(force=True)

    async def _emit(self, *, force: bool = False) -> None:
        async with self._lock:
            now = monotonic()
            if not force and self._last_report is not None and now - self._last_report < 0.4:
                return
            sample_start = self._last_report
            if self._network_start is not None:
                sample_start = max(sample_start or self._network_start, self._network_start)
            elapsed = now - sample_start if sample_start is not None else 0.0
            speed = (
                (self._network_bytes - self._reported_network_bytes) / elapsed
                if elapsed > 0.0 else 0.0
            )
            self._last_report = now
            self._reported_network_bytes = self._network_bytes
            total_files = len(self._sizes)
            if self._completed_files == total_files:
                progress = 1.0
            elif self._bytes_total:
                progress = min(0.99, self._bytes_done / self._bytes_total)
            else:
                progress = self._completed_files / total_files
            await self._on_progress(progress, {
                "completed_files": self._completed_files,
                "total_files": total_files,
                "cached_files": self._cached_files,
                "bytes_done": self._bytes_done,
                "bytes_total": self._bytes_total,
                "speed_bps": speed,
                "current_file": self._current_file,
            })
