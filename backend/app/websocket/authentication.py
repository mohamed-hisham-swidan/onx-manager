from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field

from fastapi import status

WS_AUTH_EXPIRED_CLOSE_CODE = status.WS_1008_POLICY_VIOLATION
WS_AUTH_EXPIRED_CLOSE_REASON = "Authentication expired"


@dataclass
class WSConnectionInfo:
    connection_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    user_id: str = ""
    sid: str | None = None
    auth_expires_at: float | None = None
    is_local: bool = False
    connected_at: float = field(default_factory=time.time)
    last_activity: float = field(default_factory=time.time)
    subscriptions: set[str] = field(default_factory=set)


class WSAuthenticator:
    IDLE_TIMEOUT = 90.0

    def __init__(self) -> None:
        self._connections: dict[str, WSConnectionInfo] = {}

    def register_connection(
        self,
        connection_id: str,
        user_id: str,
        *,
        sid: str | None = None,
        auth_expires_at: float | None = None,
        is_local: bool = False,
    ) -> WSConnectionInfo:
        info = WSConnectionInfo(
            connection_id=connection_id,
            user_id=user_id,
            sid=sid,
            auth_expires_at=auth_expires_at,
            is_local=is_local,
        )
        self._connections[connection_id] = info
        return info

    def get_connection(self, connection_id: str) -> WSConnectionInfo | None:
        return self._connections.get(connection_id)

    def remove_connection(self, connection_id: str) -> None:
        self._connections.pop(connection_id, None)

    def is_auth_expired(self, connection_id: str, *, now: float | None = None) -> bool:
        info = self._connections.get(connection_id)
        if info is None:
            return True
        if info.auth_expires_at is None:
            return False
        current = time.time() if now is None else now
        return current >= info.auth_expires_at

    def get_connection_ids_by_session_ids(self, session_ids: Iterable[str]) -> list[str]:
        target_sids = {str(s).strip() for s in session_ids if s and str(s).strip()}
        if not target_sids:
            return []
        return [
            cid
            for cid, info in self._connections.items()
            if info.sid is not None and info.sid in target_sids
        ]

    def get_ambient_local_connection_ids(self) -> list[str]:
        return [cid for cid, info in self._connections.items() if info.is_local]

    def update_activity(self, connection_id: str) -> None:
        info = self._connections.get(connection_id)
        if info is not None:
            info.last_activity = time.time()

    def is_idle(self, connection_id: str) -> bool:
        info = self._connections.get(connection_id)
        if info is None:
            return True
        return time.time() - info.last_activity > self.IDLE_TIMEOUT

    @property
    def active_connections(self) -> int:
        return len(self._connections)
