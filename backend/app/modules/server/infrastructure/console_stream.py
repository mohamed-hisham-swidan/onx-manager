from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.core.event_bus import EventBus
from app.core.persistence.db import database
from app.modules.server.infrastructure.models import ServerModel

logger = logging.getLogger(__name__)

MAX_BUFFER_LINES = 2000
BUFFER_RETAIN_ON_DROP = 500
MAX_BATCH_LINES = 50
BATCH_TIMEOUT_SECONDS = 0.1
DEBOUNCE_SECONDS = 5.0
MAX_FRAME_BYTES = 64 * 1024  # 64 KB per WS frame (well under 256 KB cap)
RECENT_START_WINDOW_SECONDS = 30.0
REATTACH_TAIL_LINES = "200"

_DOCKER_DAEMON_ERROR_PREFIXES = (
    "error response from daemon:",
    "error: no such container",
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "permission denied while trying to connect to the docker daemon",
)


def _is_docker_daemon_error(line: str) -> bool:
    """Return True when a line is a Docker CLI/daemon error rather than container output."""
    lower = line.strip().lower()
    return any(lower.startswith(prefix) for prefix in _DOCKER_DAEMON_ERROR_PREFIXES)


def partition_lines_by_size(lines: list[str], max_bytes: int = MAX_FRAME_BYTES) -> list[list[str]]:
    """Partition a list of strings into sub-lists whose JSON byte length stays <= max_bytes."""
    if not lines:
        return []
    chunks: list[list[str]] = []
    current_chunk: list[str] = []
    current_bytes = 2  # account for '[]'

    for line in lines:
        line_bytes = len(json.dumps(line, ensure_ascii=False).encode("utf-8")) + 1  # comma
        if current_chunk and (current_bytes + line_bytes > max_bytes):
            chunks.append(current_chunk)
            current_chunk = [line]
            current_bytes = 2 + line_bytes
        else:
            current_chunk.append(line)
            current_bytes += line_bytes

    if current_chunk:
        chunks.append(current_chunk)
    return chunks


class ConsoleStreamManager:
    """Manages demand-driven follower loops for live servers and test containers.

    Active only when channel subscriber count >= 1; shuts down after a 5s debounce
    when subscribers drop to 0. Emits visible backpressure drop markers on queue overflow.
    """

    def __init__(
        self,
        broadcast_fn: Callable[[str, list[str]], Awaitable[int]],
        debounce_seconds: float = DEBOUNCE_SECONDS,
        batch_lines: int = MAX_BATCH_LINES,
        batch_timeout: float = BATCH_TIMEOUT_SECONDS,
        max_buffer_lines: int = MAX_BUFFER_LINES,
        event_bus: EventBus | None = None,
    ) -> None:
        self._broadcast_fn = broadcast_fn
        self._event_bus = event_bus
        self._debounce_seconds = debounce_seconds
        self._batch_lines = batch_lines
        self._batch_timeout = batch_timeout
        self._max_buffer_lines = max_buffer_lines
        self._streams: dict[str, asyncio.Task[None]] = {}
        self._debounce_tasks: dict[str, asyncio.Task[None]] = {}
        self._wake_events: dict[str, asyncio.Event] = {}
        self._active_procs: dict[str, asyncio.subprocess.Process] = {}
        self._recent_starts: dict[str, float] = {}
        self._lock = asyncio.Lock()
        self._running = False

    def is_channel_active(self, channel: str) -> bool:
        return channel in self._streams and not self._streams[channel].done()

    def _get_wake_event(self, channel: str) -> asyncio.Event:
        event = self._wake_events.get(channel)
        if event is None:
            event = asyncio.Event()
            self._wake_events[channel] = event
        return event

    def _has_recent_start(self, channel: str) -> bool:
        ts = self._recent_starts.get(channel)
        if ts is None:
            return False
        return (time.monotonic() - ts) <= RECENT_START_WINDOW_SECONDS

    def notify_container_started(self, server_id: str) -> bool:
        """Signal an active stream to re-resolve and attach to a newly started container."""
        channel = (
            server_id
            if self._is_console_channel(server_id)
            else f"server:{server_id}:console"
        )
        self._recent_starts[channel] = time.monotonic()
        task = self._streams.get(channel)
        if task is None or task.done():
            return False
        self._get_wake_event(channel).set()
        proc = self._active_procs.get(channel)
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                proc.kill()
        return True

    async def _wait_or_wake(self, channel: str | None, timeout: float) -> bool:
        if channel is None:
            await asyncio.sleep(timeout)
            return False
        wake = self._get_wake_event(channel)
        if wake.is_set():
            wake.clear()
            return True
        try:
            await asyncio.wait_for(wake.wait(), timeout=timeout)
            wake.clear()
            return True
        except TimeoutError:
            return False

    async def on_subscription_change(self, channel: str, count: int) -> None:
        """Invoked by ConnectionRegistry when subscriber count for a channel changes."""
        if not self._is_console_channel(channel):
            return

        async with self._lock:
            if count > 0:
                # Cancel pending debounce shutdown if active
                deb = self._debounce_tasks.pop(channel, None)
                if deb and not deb.done():
                    deb.cancel()

                # Start follower task if not already running
                task = self._streams.get(channel)
                if task is None or task.done():
                    self._streams[channel] = asyncio.create_task(
                        self._run_stream_loop(channel),
                        name=f"console-stream-{channel}",
                    )
            else:
                # Subscribers dropped to 0: start debounce stop
                if channel in self._streams and channel not in self._debounce_tasks:
                    self._debounce_tasks[channel] = asyncio.create_task(
                        self._debounce_stop(channel),
                        name=f"console-debounce-{channel}",
                    )

    async def _debounce_stop(self, channel: str) -> None:
        try:
            await asyncio.sleep(self._debounce_seconds)
            async with self._lock:
                self._debounce_tasks.pop(channel, None)
                task = self._streams.pop(channel, None)
                if task and not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        except asyncio.CancelledError:
            pass

    async def start(self) -> None:
        self._running = True

    async def stop(self) -> None:
        self._running = False
        async with self._lock:
            for deb in self._debounce_tasks.values():
                if not deb.done():
                    deb.cancel()
            self._debounce_tasks.clear()

            for task in self._streams.values():
                if not task.done():
                    task.cancel()
            for task in list(self._streams.values()):
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._streams.clear()
            self._wake_events.clear()
            self._active_procs.clear()

    @staticmethod
    def _is_console_channel(channel: str) -> bool:
        parts = channel.split(":")
        return len(parts) == 3 and parts[0] in ("server", "test") and parts[2] == "console"

    async def _resolve_target(self, channel: str) -> tuple[str, str, Path | None]:
        """Resolve channel to (target_name, mode, log_path).

        mode is one of: "docker", "tmux", "file_tail".
        log_path is populated when mode is "file_tail".
        """
        parts = channel.split(":")
        target_type = parts[0]
        target_id = parts[1]

        if target_type == "test":
            return f"onx-test-{target_id}", "docker", None

        # Live server
        async with database.session_factory() as session:
            server = await session.get(ServerModel, target_id)
            if server:
                external_id = server.external_id or ""

                server_dir: Path | None = None
                if server.root_path:
                    server_dir = Path(server.root_path)
                    if server.working_directory and server.working_directory != ".":
                        server_dir = server_dir / server.working_directory
                if not server_dir:
                    from app.core.config import AppSettings

                    server_dir = Path(AppSettings().servers_data_dir).resolve() / target_id

                log_path = server_dir / "logs" / "latest.log"

                # Docker provider
                if external_id:
                    return external_id, "docker", None

                # Stopped Docker server: use disk log fallback
                return "", "file_tail", log_path

        from app.core.config import AppSettings

        default_dir = Path(AppSettings().servers_data_dir).resolve() / target_id
        return "", "file_tail", default_dir / "logs" / "latest.log"

    async def _run_stream_loop(self, channel: str) -> None:
        queue: asyncio.Queue[str] = asyncio.Queue()
        flusher_task: asyncio.Task[None] | None = None
        producer_task: asyncio.Task[None] | None = None

        try:
            target_name, mode, log_path = await self._resolve_target(channel)

            flusher_task = asyncio.create_task(
                self._flusher(channel, queue),
                name=f"flusher-{channel}",
            )

            if mode == "docker" and target_name:
                initial_tail = (
                    REATTACH_TAIL_LINES if self._has_recent_start(channel) else "0"
                )
                producer_task = asyncio.create_task(
                    self._docker_logs_producer(
                        target_name,
                        queue,
                        tail=initial_tail,
                        channel=channel,
                    ),
                    name=f"docker-producer-{channel}",
                )
            elif channel.startswith("server:"):
                # Single authoritative source: never tail logs/latest.log (a different
                # line format than container stdout) next to the docker history the HTTP
                # endpoint serves. Wait for the container, then follow its stdout only.
                producer_task = asyncio.create_task(
                    self._await_container_producer(channel, queue),
                    name=f"await-container-producer-{channel}",
                )
            elif log_path is not None:
                producer_task = asyncio.create_task(
                    self._file_tail_producer(log_path, queue),
                    name=f"file-tail-producer-{channel}",
                )

            if producer_task is None:
                return

            done, pending = await asyncio.wait(
                [producer_task, flusher_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await p
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning("Console stream loop failed for %s: %s", channel, exc)
        finally:
            self._wake_events.pop(channel, None)
            self._active_procs.pop(channel, None)
            if producer_task and not producer_task.done():
                producer_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await producer_task
            if flusher_task and not flusher_task.done():
                flusher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await flusher_task

    async def _enqueue_line(self, queue: asyncio.Queue[str], line: str) -> None:
        """Enqueue line with backpressure buffer drop & visible marker injection (Task 8)."""
        if queue.qsize() >= self._max_buffer_lines:
            dropped = 0
            retain = min(BUFFER_RETAIN_ON_DROP, max(1, self._max_buffer_lines // 2))
            while queue.qsize() > retain:
                try:
                    queue.get_nowait()
                    dropped += 1
                except asyncio.QueueEmpty:
                    break
            if dropped > 0:
                marker = f"[{dropped} lines dropped — buffer overflow]"
                await queue.put(marker)
        await queue.put(line)

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader, container_name: str) -> None:
        try:
            while True:
                line = await stream.readline()
                if not line:
                    break
                logger.debug(
                    "docker logs stderr [%s]: %s",
                    container_name,
                    line.decode("utf-8", errors="replace").rstrip(),
                )
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("docker logs stderr reader error [%s]: %s", container_name, exc)

    async def _await_container_producer(
        self,
        channel: str,
        queue: asyncio.Queue[str],
        poll_seconds: float = 1.0,
    ) -> None:
        """Poll until the server has a container, then stream its docker logs."""
        while self._running:
            try:
                target_name, mode, _ = await self._resolve_target(channel)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.debug("await container resolve failed for %s: %s", channel, exc)
                target_name, mode = "", "file_tail"
            if mode == "docker" and target_name:
                # Small tail covers lines emitted before the container was discovered;
                # clients de-duplicate overlap against the HTTP history.
                try:
                    await self._docker_logs_producer(
                        target_name,
                        queue,
                        tail=REATTACH_TAIL_LINES,
                        channel=channel,
                    )
                except TypeError:
                    await self._docker_logs_producer(
                        target_name, queue, tail=REATTACH_TAIL_LINES
                    )
                return
            try:
                await self._wait_or_wake(channel, poll_seconds)
            except asyncio.CancelledError:
                return

    async def _container_exited(self, channel: str | None, name: str) -> bool:
        if channel and channel.startswith("server:") and self._event_bus is not None:
            from app.modules.server.application.lifecycle_lock import (
                get_lifecycle_lease_manager,
            )
            from app.modules.server.application.reconciliation import (
                check_container_exit,
                sql_get_server,
            )
            from app.modules.server.domain.aggregate import ServerStatus
            from app.modules.shared.value_objects import ServerId

            sid = channel.split(":")[1]
            server = await sql_get_server(ServerId(sid))
            if server.runtime.external_id != name:
                return False
            if server.status in (ServerStatus.STOPPED, ServerStatus.CRASHED):
                return True
            if not await get_lifecycle_lease_manager().has_active_lease(sid):
                return await check_container_exit(server, self._event_bus)

        from app.modules.server.infrastructure.providers import provider_factory
        from app.modules.server.infrastructure.providers.base import (
            ServerHandle,
            ServerRuntimeStatus,
        )

        async with asyncio.timeout(3):
            status = await provider_factory.get("docker").status(ServerHandle("docker", "", name))
        return status in (ServerRuntimeStatus.STOPPED, ServerRuntimeStatus.EXITED_ERROR)

    async def _stream_pipe_lines(
        self,
        stream: asyncio.StreamReader | None,
        queue: asyncio.Queue[str],
        container_name: str,
        *,
        filter_daemon_errors: bool,
        cursor: list[str],
        since: str,
    ) -> None:
        if stream is None:
            return
        while self._running:
            raw_line = await stream.readline()
            if not raw_line:
                break
            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if filter_daemon_errors and _is_docker_daemon_error(line):
                logger.debug("docker logs daemon stderr [%s]: %s", container_name, line)
                continue
            stamp, _, _ = line.partition(" ")
            if stamp.endswith("Z") and len(stamp) >= 20 and stamp[10] == "T":
                # Docker --since includes the boundary. Never drop equal timestamps
                # within a live batch, only the prefix from a previous attachment.
                if stamp <= since:
                    continue
                if stamp > cursor[0]:
                    cursor[0] = stamp
            await self._enqueue_line(queue, line)

    async def _docker_logs_producer(
        self,
        container_name: str,
        queue: asyncio.Queue[str],
        tail: str = "0",
        *,
        channel: str | None = None,
    ) -> None:
        backoff = 0.5
        current_container = container_name
        current_tail = tail
        cursor = [""]
        exited = False
        first_attempt = True
        while self._running:
            if channel is not None and not first_attempt:
                try:
                    resolved_name, resolved_mode, _ = await self._resolve_target(channel)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    logger.debug("re-resolve failed for %s: %s", channel, exc)
                    resolved_name, resolved_mode = current_container, "docker"
                if resolved_mode != "docker" or not resolved_name:
                    current_tail = REATTACH_TAIL_LINES
                    try:
                        woken = await self._wait_or_wake(channel, min(backoff, 1.0))
                    except asyncio.CancelledError:
                        break
                    backoff = 0.5 if woken else min(2.0, backoff * 2)
                    continue
                if resolved_name != current_container:
                    current_container = resolved_name
                    current_tail = REATTACH_TAIL_LINES
                    cursor[0] = ""
                    exited = False
                    backoff = 0.5
                elif exited:
                    if await self._wait_or_wake(channel, 10.0):
                        exited = False
                        current_tail = REATTACH_TAIL_LINES
                        cursor[0] = ""
                    continue
            first_attempt = False

            proc = None
            stderr_task: asyncio.Task[None] | None = None
            try:
                # Keep stderr separated so transient Docker daemon errors (e.g.
                # "No such container" during container swap) are filtered out while
                # genuine container stderr (JVM errors / crash traces) still streams.
                since = cursor[0]
                position = ("--since", since) if since else ("--tail", current_tail)
                proc = await asyncio.create_subprocess_exec(
                    "docker",
                    "logs",
                    "--follow",
                    "--timestamps",
                    *position,
                    current_container,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    limit=1024 * 1024,
                )
                if channel is not None:
                    self._active_procs[channel] = proc
                started = time.monotonic()
                current_tail = "0"

                if proc.stderr is not None:
                    stderr_task = asyncio.create_task(
                        self._stream_pipe_lines(
                            proc.stderr,
                            queue,
                            current_container,
                            filter_daemon_errors=True,
                            cursor=cursor,
                            since=since,
                        ),
                        name=f"docker-stderr-{current_container}",
                    )
                await self._stream_pipe_lines(
                    proc.stdout,
                    queue,
                    current_container,
                    filter_daemon_errors=True,
                    cursor=cursor,
                    since=since,
                )
                if stderr_task is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await stderr_task
                await proc.wait()
                if time.monotonic() - started >= 10:
                    backoff = 0.5
                if self._running and (proc.returncode == 0 or self._event_bus is not None):
                    exited = await self._container_exited(channel, current_container)
                    if exited:
                        if channel is None:
                            return
                        continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug(
                    "docker logs stream for %s encountered: %s", current_container, exc
                )
            finally:
                if stderr_task is not None and not stderr_task.done():
                    stderr_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stderr_task
                if channel is not None and self._active_procs.get(channel) is proc:
                    self._active_procs.pop(channel, None)
                if proc and proc.returncode is None:
                    with contextlib.suppress(Exception):
                        proc.kill()
                    with contextlib.suppress(Exception):
                        await proc.wait()

            if not self._running:
                break
            try:
                woken = await self._wait_or_wake(channel, backoff)
            except asyncio.CancelledError:
                break
            if woken:
                cursor[0] = ""
                current_tail = REATTACH_TAIL_LINES
            backoff = 0.5 if woken else min(5.0, backoff * 2)

    async def _file_tail_producer(
        self,
        log_path: Path,
        queue: asyncio.Queue[str],
    ) -> None:
        log_path = Path(log_path)
        last_offset = 0
        try:
            if log_path.is_file():
                last_offset = log_path.stat().st_size
        except OSError:
            last_offset = 0

        while self._running:
            try:
                if log_path.is_file():
                    current_size = log_path.stat().st_size
                    if current_size < last_offset:
                        # File was truncated or rotated
                        last_offset = 0

                    if current_size > last_offset:
                        with open(log_path, encoding="utf-8", errors="replace") as f:
                            f.seek(last_offset)
                            while self._running:
                                line = f.readline()
                                if not line:
                                    break
                                await self._enqueue_line(queue, line.rstrip("\r\n"))
                                last_offset = f.tell()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("file tail producer for %s encountered: %s", log_path, exc)

            try:
                await asyncio.sleep(0.25)
            except asyncio.CancelledError:
                break

    async def _flusher(
        self,
        channel: str,
        queue: asyncio.Queue[str],
    ) -> None:
        while self._running:
            batch: list[str] = []
            try:
                first = await asyncio.wait_for(queue.get(), timeout=self._batch_timeout)
                batch.append(first)
                while len(batch) < self._batch_lines and not queue.empty():
                    batch.append(queue.get_nowait())
            except TimeoutError:
                pass
            except asyncio.CancelledError:
                break

            if batch:
                chunks = partition_lines_by_size(batch, max_bytes=MAX_FRAME_BYTES)
                for chunk in chunks:
                    try:
                        await self._broadcast_fn(channel, chunk)
                    except Exception as exc:
                        logger.debug("Broadcast failed on %s: %s", channel, exc)
