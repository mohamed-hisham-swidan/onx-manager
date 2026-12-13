from __future__ import annotations

import asyncio
import contextlib
import inspect
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket, status

from app.websocket.authentication import (
    WS_AUTH_EXPIRED_CLOSE_CODE,
    WS_AUTH_EXPIRED_CLOSE_REASON,
)

DEFAULT_SEND_TIMEOUT_SECONDS = 2.0
DEFAULT_CLOSE_TIMEOUT_SECONDS = 1.0
DEFAULT_MAX_PENDING_SENDS = 8

ChannelAuthorizerFn = Callable[[str], bool | Awaitable[bool]]
EventFrame = Callable[[str], bytes | None]


@dataclass
class _ConnectionEntry:
    connection_id: str
    ws: WebSocket
    user_id: str | None = None
    auth_expires_at: float | None = None
    channel_authorizer: ChannelAuthorizerFn | None = None
    channels: set[str] = field(default_factory=set)
    active: bool = True
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_sends: int = 0
    in_flight_send_task: asyncio.Task[Any] | None = None
    close_started: bool = False

    def is_expired(self, now: float | None = None) -> bool:
        if self.auth_expires_at is None:
            return False
        current = time.time() if now is None else now
        return current >= self.auth_expires_at

    def remaining_auth_seconds(self, now: float | None = None) -> float | None:
        if self.auth_expires_at is None:
            return None
        current = time.time() if now is None else now
        return self.auth_expires_at - current


class ConnectionRegistry:
    def __init__(
        self,
        *,
        send_timeout: float = DEFAULT_SEND_TIMEOUT_SECONDS,
        close_timeout: float = DEFAULT_CLOSE_TIMEOUT_SECONDS,
        max_pending_sends: int = DEFAULT_MAX_PENDING_SENDS,
    ) -> None:
        self._entries: dict[str, _ConnectionEntry] = {}
        self._user_connections: dict[str, set[str]] = defaultdict(set)
        self._channel_connections: dict[str, set[str]] = defaultdict(set)
        self._connection_channels: dict[str, set[str]] = defaultdict(set)
        # Persistent channel bindings keyed by user_id.  Unlike the live maps
        # above, these survive disconnect so that offline users remain visible
        # to _find_disconnected_user_ids for offline buffering (Decision 3).
        self._user_channel_bindings: dict[str, set[str]] = defaultdict(set)
        self._subscription_listeners: list[Any] = []
        self._lock = asyncio.Lock()
        self._revocation_generation: int = 0
        self._send_timeout = max(0.05, float(send_timeout))
        self._close_timeout = max(0.05, float(close_timeout))
        self._max_pending_sends = max(1, int(max_pending_sends))

    @property
    def revocation_generation(self) -> int:
        return self._revocation_generation

    def bump_revocation_generation(self) -> int:
        self._revocation_generation += 1
        return self._revocation_generation

    def is_active(self, connection_id: str) -> bool:
        entry = self._entries.get(connection_id)
        return entry is not None and entry.active

    def mark_inactive_sync(self, connection_ids: Iterable[str]) -> list[str]:
        """Synchronously mark connections unsendable and cancel in-flight sends."""
        current = asyncio.current_task()
        marked: list[str] = []
        for cid in connection_ids:
            entry = self._entries.get(cid)
            if entry is None:
                continue
            entry.active = False
            task = entry.in_flight_send_task
            if task is not None and task is not current and not task.done():
                task.cancel()
            marked.append(cid)
        return marked

    def mark_user_inactive_sync(self, user_id: str) -> list[str]:
        """Synchronously mark all connections for a user unsendable."""
        cids = list(self._user_connections.get(user_id, set()))
        return self.mark_inactive_sync(cids)

    def add_subscription_listener(self, listener: Any) -> None:
        """Register a callback (channel: str, count: int) invoked on subscriber count changes."""
        self._subscription_listeners.append(listener)

    async def get_channel_subscriber_count(self, channel: str) -> int:
        async with self._lock:
            return len(self._channel_connections.get(channel, set()))

    async def register(
        self,
        connection_id: str,
        ws: WebSocket,
        *,
        user_id: str | None = None,
        auth_expires_at: float | None = None,
        channel_authorizer: ChannelAuthorizerFn | None = None,
        expected_revocation_gen: int | None = None,
    ) -> bool:
        async with self._lock:
            if (
                expected_revocation_gen is not None
                and self._revocation_generation != expected_revocation_gen
            ):
                return False
            existing_channels = set(self._connection_channels.get(connection_id, set()))
            entry = _ConnectionEntry(
                connection_id=connection_id,
                ws=ws,
                user_id=user_id,
                auth_expires_at=auth_expires_at,
                channel_authorizer=channel_authorizer,
                channels=existing_channels,
            )
            self._entries[connection_id] = entry
            if user_id is not None:
                self._user_connections[user_id].add(connection_id)
            return True

    async def deregister(self, connection_id: str) -> None:
        self.mark_inactive_sync((connection_id,))
        affected: list[tuple[str, int]] = []
        async with self._lock:
            entry = self._entries.pop(connection_id, None)
            if entry is not None:
                entry.active = False
                entry.channels.clear()
            channels = self._connection_channels.pop(connection_id, set())
            for ch in channels:
                self._channel_connections[ch].discard(connection_id)
                count = len(self._channel_connections[ch])
                if not self._channel_connections[ch]:
                    del self._channel_connections[ch]
                affected.append((ch, count))
            for user_id, conns in list(self._user_connections.items()):
                conns.discard(connection_id)
                if not conns:
                    del self._user_connections[user_id]
            # NOTE: _user_channel_bindings is intentionally NOT cleared here.
            # Bindings persist so that the dispatcher can buffer events for
            # offline users.  Eviction is handled by EventDispatcher.

        await self._notify_subscription_listeners(affected)

    async def invalidate_connection(
        self,
        connection_id: str,
        *,
        code: int = status.WS_1008_POLICY_VIOLATION,
        reason: str = "Session invalidated",
    ) -> bool:
        count = await self.invalidate_connections((connection_id,), code=code, reason=reason)
        return count > 0

    async def invalidate_connections(
        self,
        connection_ids: Iterable[str],
        *,
        code: int = status.WS_1008_POLICY_VIOLATION,
        reason: str = "Session invalidated",
    ) -> int:
        cids = list(dict.fromkeys(connection_ids))
        if not cids:
            return 0
        # Synchronously mark all affected inactive & cancel in-flight sends
        # before any suspension point.
        self.mark_inactive_sync(cids)

        current = asyncio.current_task()
        to_close: list[_ConnectionEntry] = []
        affected: list[tuple[str, int]] = []
        removed = 0

        async with self._lock:
            for cid in cids:
                entry = self._entries.pop(cid, None)
                if entry is not None:
                    removed += 1
                    entry.active = False
                    entry.channels.clear()
                    task = entry.in_flight_send_task
                    if task is not None and task is not current and not task.done():
                        task.cancel()
                    if not entry.close_started:
                        entry.close_started = True
                        to_close.append(entry)

                channels = self._connection_channels.pop(cid, set())
                for ch in channels:
                    self._channel_connections[ch].discard(cid)
                    count = len(self._channel_connections[ch])
                    if not self._channel_connections[ch]:
                        del self._channel_connections[ch]
                    affected.append((ch, count))
                for user_id, conns in list(self._user_connections.items()):
                    conns.discard(cid)
                    if not conns:
                        del self._user_connections[user_id]

        if to_close:
            await asyncio.gather(
                *(self._close_ws_bounded(entry.ws, code=code, reason=reason) for entry in to_close),
                return_exceptions=True,
            )
        await self._notify_subscription_listeners(affected)
        return removed

    async def invalidate_user(
        self,
        user_id: str,
        *,
        code: int = status.WS_1008_POLICY_VIOLATION,
        reason: str = "Session invalidated",
        clear_bindings: bool = True,
    ) -> list[str]:
        self.mark_user_inactive_sync(user_id)
        current = asyncio.current_task()
        to_close: list[_ConnectionEntry] = []
        affected: list[tuple[str, int]] = []

        async with self._lock:
            cids = list(self._user_connections.pop(user_id, set()))
            if clear_bindings:
                self._user_channel_bindings.pop(user_id, None)
            for cid in cids:
                entry = self._entries.pop(cid, None)
                if entry is not None:
                    entry.active = False
                    entry.channels.clear()
                    task = entry.in_flight_send_task
                    if task is not None and task is not current and not task.done():
                        task.cancel()
                    if not entry.close_started:
                        entry.close_started = True
                        to_close.append(entry)

                channels = self._connection_channels.pop(cid, set())
                for ch in channels:
                    self._channel_connections[ch].discard(cid)
                    count = len(self._channel_connections[ch])
                    if not self._channel_connections[ch]:
                        del self._channel_connections[ch]
                    affected.append((ch, count))

        if to_close:
            await asyncio.gather(
                *(self._close_ws_bounded(entry.ws, code=code, reason=reason) for entry in to_close),
                return_exceptions=True,
            )
        await self._notify_subscription_listeners(affected)
        return cids

    async def get(self, connection_id: str) -> WebSocket | None:
        async with self._lock:
            entry = self._entries.get(connection_id)
            if entry is not None and entry.active:
                return entry.ws
            return None

    async def get_by_user(self, user_id: str) -> list[WebSocket]:
        async with self._lock:
            conn_ids = self._user_connections.get(user_id, set())
            return [
                self._entries[cid].ws
                for cid in conn_ids
                if cid in self._entries and self._entries[cid].active
            ]

    async def get_user_connection_entries(
        self, user_id: str
    ) -> list[tuple[str, WebSocket]]:
        async with self._lock:
            conn_ids = list(self._user_connections.get(user_id, set()))
            return [
                (cid, self._entries[cid].ws)
                for cid in conn_ids
                if cid in self._entries and self._entries[cid].active
            ]

    async def clear_user_bindings(self, user_id: str) -> None:
        async with self._lock:
            self._user_channel_bindings.pop(user_id, None)

    async def get_by_channel(self, channel: str) -> list[WebSocket]:
        async with self._lock:
            conn_ids = self._channel_connections.get(channel, set())
            return [
                self._entries[cid].ws
                for cid in conn_ids
                if cid in self._entries and self._entries[cid].active
            ]

    async def link_user(self, user_id: str, connection_id: str) -> None:
        async with self._lock:
            self._user_connections[user_id].add(connection_id)
            entry = self._entries.get(connection_id)
            if entry is not None:
                entry.user_id = user_id

    async def subscribe(self, connection_id: str, channel: str) -> None:
        count = 0
        async with self._lock:
            entry = self._entries.get(connection_id)
            if entry is None or not entry.active or entry.is_expired():
                return
            self._channel_connections[channel].add(connection_id)
            self._connection_channels[connection_id].add(channel)
            entry.channels.add(channel)
            count = len(self._channel_connections[channel])
        await self._notify_subscription_listeners([(channel, count)])

    async def unsubscribe(self, connection_id: str, channel: str) -> None:
        count = 0
        async with self._lock:
            self._channel_connections[channel].discard(connection_id)
            count = len(self._channel_connections[channel])
            if not self._channel_connections[channel]:
                del self._channel_connections[channel]
            self._connection_channels[connection_id].discard(channel)
            entry = self._entries.get(connection_id)
            if entry is not None:
                entry.channels.discard(channel)
        await self._notify_subscription_listeners([(channel, count)])

    async def get_subscriptions(self, connection_id: str) -> set[str]:
        async with self._lock:
            return set(self._connection_channels.get(connection_id, set()))

    async def send(self, connection_id: str, data: bytes) -> bool:
        async with self._lock:
            entry = self._entries.get(connection_id)
        if entry is None or not entry.active:
            return False
        return await self._send_to_entry(entry, data, channels=None)

    async def broadcast(self, channel: str, data: bytes) -> int:
        return await self.broadcast_channels({channel}, data)

    async def broadcast_channels(self, channels: set[str], data: bytes | EventFrame) -> int:
        if not channels:
            return 0
        async with self._lock:
            candidate_ids: set[str] = set()
            for ch in channels:
                candidate_ids.update(self._channel_connections.get(ch, ()))
            targets: list[tuple[_ConnectionEntry, set[str]]] = []
            for cid in candidate_ids:
                entry = self._entries.get(cid)
                if entry is None or not entry.active:
                    continue
                matched = entry.channels & channels
                if matched:
                    targets.append((entry, matched))

        if not targets:
            return 0

        results = await asyncio.gather(
            *(self._send_to_entry(entry, data, channels=matched) for entry, matched in targets),
            return_exceptions=True,
        )
        return sum(1 for r in results if r is True)

    async def bind_user_channel(self, user_id: str, channel: str) -> None:
        """Record a persistent user↔channel intent binding (survives disconnect)."""
        async with self._lock:
            self._user_channel_bindings[user_id].add(channel)

    async def unbind_user_channel(self, user_id: str, channel: str) -> None:
        """Remove a persistent user↔channel intent binding."""
        async with self._lock:
            self._user_channel_bindings[user_id].discard(channel)
            if not self._user_channel_bindings[user_id]:
                self._user_channel_bindings.pop(user_id, None)

    @property
    def active_connections(self) -> int:
        return len(self._entries)

    def _effective_timeout(self, entry: _ConnectionEntry) -> float | None:
        remaining_auth = entry.remaining_auth_seconds()
        if remaining_auth is None:
            return self._send_timeout
        if remaining_auth <= 0:
            return None
        return min(self._send_timeout, remaining_auth)

    async def _send_to_entry(
        self,
        entry: _ConnectionEntry,
        data: bytes | EventFrame,
        *,
        channels: set[str] | None,
    ) -> bool:
        if not entry.active:
            return False
        if entry.is_expired():
            await self.invalidate_connection(
                entry.connection_id,
                code=WS_AUTH_EXPIRED_CLOSE_CODE,
                reason=WS_AUTH_EXPIRED_CLOSE_REASON,
            )
            return False
        if entry.pending_sends >= self._max_pending_sends:
            await self.invalidate_connection(
                entry.connection_id, code=1013, reason="Delivery overloaded",
            )
            return False

        entry.pending_sends += 1
        sent = False
        invalidate_reason: tuple[int, str] | None = None
        deregister_only = False
        lock_acquired = False

        try:
            wait_timeout = self._effective_timeout(entry)
            if wait_timeout is None:
                invalidate_reason = (WS_AUTH_EXPIRED_CLOSE_CODE, WS_AUTH_EXPIRED_CLOSE_REASON)
            else:
                try:
                    async with asyncio.timeout(wait_timeout):
                        await entry.send_lock.acquire()
                        lock_acquired = True
                except TimeoutError:
                    invalidate_reason = (
                        (WS_AUTH_EXPIRED_CLOSE_CODE, WS_AUTH_EXPIRED_CLOSE_REASON)
                        if entry.is_expired()
                        else (1013, "Delivery overloaded")
                    )

            if lock_acquired and entry.active:
                if entry.is_expired():
                    invalidate_reason = (WS_AUTH_EXPIRED_CLOSE_CODE, WS_AUTH_EXPIRED_CLOSE_REASON)
                else:
                    authorized = True
                    authorized_channel: str | None = None
                    if channels is not None:
                        current_matched = entry.channels & channels
                        if not current_matched:
                            authorized = False
                        elif entry.channel_authorizer is None:
                            authorized_channel = next(iter(current_matched))
                        else:
                            authorized = False
                            for ch in current_matched:
                                try:
                                    res = entry.channel_authorizer(ch)
                                    if inspect.isawaitable(res):
                                        async with asyncio.timeout(
                                            self._effective_timeout(entry) or 0,
                                        ):
                                            allowed = await res
                                    else:
                                        allowed = res
                                except TimeoutError:
                                    invalidate_reason = (
                                        (WS_AUTH_EXPIRED_CLOSE_CODE, WS_AUTH_EXPIRED_CLOSE_REASON)
                                        if entry.is_expired()
                                        else (1013, "Authorization check timed out")
                                    )
                                    break
                                except Exception:
                                    allowed = False
                                if allowed:
                                    authorized_channel = ch
                                    authorized = True
                                    break
                            # Immediately re-guard liveness, expiry, and current subscription
                            # after any awaited ACL lookup.
                            if authorized:
                                if not entry.active:
                                    authorized = False
                                elif entry.is_expired():
                                    authorized = False
                                    invalidate_reason = (
                                        WS_AUTH_EXPIRED_CLOSE_CODE,
                                        WS_AUTH_EXPIRED_CLOSE_REASON,
                                    )
                                elif authorized_channel not in entry.channels:
                                    authorized = False

                    if authorized:
                        send_timeout = self._effective_timeout(entry)
                        if send_timeout is None:
                            invalidate_reason = (
                                WS_AUTH_EXPIRED_CLOSE_CODE,
                                WS_AUTH_EXPIRED_CLOSE_REASON,
                            )
                        else:
                            send_task = asyncio.create_task(
                                self._write_frame(entry, data, authorized_channel)
                            )
                            entry.in_flight_send_task = send_task
                            try:
                                sent = await asyncio.wait_for(send_task, timeout=send_timeout)
                            except TimeoutError:
                                if entry.is_expired():
                                    invalidate_reason = (
                                        WS_AUTH_EXPIRED_CLOSE_CODE,
                                        WS_AUTH_EXPIRED_CLOSE_REASON,
                                    )
                                else:
                                    invalidate_reason = (
                                        status.WS_1008_POLICY_VIOLATION,
                                        "Send timeout",
                                    )
                            except asyncio.CancelledError:
                                current = asyncio.current_task()
                                if current is not None and current.cancelling() > 0:
                                    raise
                                # Cancelled by invalidation of this connection.
                            except Exception:
                                deregister_only = True
                            finally:
                                if entry.in_flight_send_task is send_task:
                                    entry.in_flight_send_task = None
                                if not send_task.done():
                                    send_task.cancel()
        finally:
            if lock_acquired:
                entry.send_lock.release()
            entry.pending_sends -= 1

        if invalidate_reason is not None:
            code, reason = invalidate_reason
            await self.invalidate_connection(entry.connection_id, code=code, reason=reason)
        elif deregister_only:
            await self.deregister(entry.connection_id)
        return sent

    async def _write_frame(
        self, entry: _ConnectionEntry, data: bytes | EventFrame, channel: str | None,
    ) -> bool:
        if (
            not entry.active
            or entry.is_expired()
            or (channel is not None and channel not in entry.channels)
        ):
            return False
        if callable(data):
            frame = data(entry.user_id or "")
            if frame is None:
                return False
            data = frame
        await entry.ws.send_bytes(data)
        return True

    async def _close_ws_bounded(self, ws: WebSocket, *, code: int, reason: str) -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                ws.close(code=code, reason=reason),
                timeout=self._close_timeout,
            )

    async def _notify_subscription_listeners(self, affected: list[tuple[str, int]]) -> None:
        for ch, count in affected:
            for listener in self._subscription_listeners:
                try:
                    res = listener(ch, count)
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
