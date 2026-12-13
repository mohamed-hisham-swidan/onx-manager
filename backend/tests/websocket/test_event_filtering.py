"""WebSocket live-event filtering, subscriptions, buffering, and redaction."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from app.core.event_bus import DomainEvent, EventBus
from app.core.persistence.db import database
from app.modules.operations.domain.events import (
    OperationLogEvent,
    OperationStartedEvent,
    OperationStepEvent,
)
from app.modules.operations.infrastructure.models import OperationModel
from app.websocket.authentication import WSAuthenticator
from app.websocket.authorization import ChannelAuthorizer, operation_action
from app.websocket.buffer import BufferedMessage, OfflineMessageBuffer
from app.websocket.dispatcher import EventDispatcher
from app.websocket.handlers import WSConnectionHandler
from app.websocket.manager import ConnectionRegistry
from app.websocket.rate_limiter import WSRateLimiter


class _FakeWS:
    def __init__(self) -> None:
        self.sent_bytes: list[bytes] = []

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def close(self, **_kwargs: Any) -> None:
        return None

    def frames(self) -> list[dict[str, Any]]:
        return [json.loads(b.decode("utf-8")) for b in self.sent_bytes]


class _BackupEvent(DomainEvent):
    event_type: str = "BackupCompletedEvent"
    server_id: str = "srv-1"
    storage_path: str = "/private/backups/srv-1/pkg.tar"
    last_log_lines: list[str] = ["line-a"]


class _ServerStartedEvent(DomainEvent):
    event_type: str = "ServerStartedEvent"
    server_id: str = "srv-1"


class _EvidenceEvent(DomainEvent):
    event_type: str = "EvidenceCollectedEvent"
    server_id: str = "srv-1"


def _ctx(
    user_id: str,
    *,
    role: str = "viewer",
    membership_role: str = "viewer",
    denied: list[str] | None = None,
    server_ids: tuple[str, ...] = ("srv-1",),
) -> dict[str, Any]:
    return {
        "user_id": user_id,
        "permissions": ["server:read"],
        "roles": [],
        "global_role": role,
        "server_memberships": {sid: membership_role for sid in server_ids},
        "owned_server_ids": [],
        "all_servers_access": False,
        "denied_permissions": denied or [],
        "db_resolved": True,
        "is_active": True,
    }


def _authorizer_with(*entries: tuple[str, dict[str, Any]]) -> ChannelAuthorizer:
    authorizer = ChannelAuthorizer()
    for user_id, ctx in entries:
        authorizer.set_user_context(user_id, ctx)
    return authorizer


def test_operation_action_mapping() -> None:
    assert operation_action("BACKUP_RESTORE") == "backups.view"
    assert operation_action("PLUGIN_INSTALL") == "plugins.view"
    assert operation_action("EXPOSURE_APPLY") == "exposure.view"
    assert operation_action("START_SERVER") == "view"
    assert operation_action("BackupCompletedEvent") == "backups.view"


def test_filter_event_allows_member_and_denies_outsider() -> None:
    authorizer = _authorizer_with(
        ("member", _ctx("member")),
        ("outsider", _ctx("outsider", server_ids=())),
    )
    event = {"event_type": "ServerStartedEvent", "server_id": "srv-1"}
    assert authorizer.filter_event("member", event) is event
    assert authorizer.filter_event("outsider", event) is None
    assert authorizer.filter_event("missing", event) is None


@pytest.mark.parametrize(
    ("event_type", "denied"),
    [
        ("BackupCompletedEvent", ["backups"]),
        ("PluginInstalledEvent", ["plugins"]),
        ("ExposureChangedEvent", ["exposure"]),
    ],
)
def test_filter_event_denied_capabilities_block_delivery(
    event_type: str, denied: list[str]
) -> None:
    allowed = _authorizer_with(("u-ok", _ctx("u-ok")))
    blocked = _authorizer_with(("u-deny", _ctx("u-deny", denied=denied)))
    event = {"event_type": event_type, "server_id": "srv-1"}
    assert allowed.filter_event("u-ok", event) is event
    assert blocked.filter_event("u-deny", event) is None


def test_filter_event_operation_types_use_denied_capabilities() -> None:
    authorizer = _authorizer_with(
        ("backup-denied", _ctx("backup-denied", denied=["backups"])),
        ("plugin-denied", _ctx("plugin-denied", denied=["plugins"])),
        ("exposure-denied", _ctx("exposure-denied", denied=["exposure"])),
        ("member", _ctx("member")),
    )
    backup_op = {
        "event_type": "OperationStartedEvent",
        "type": "BACKUP_RESTORE",
        "server_id": "srv-1",
        "operation_id": "op-1",
    }
    assert authorizer.filter_event("backup-denied", backup_op) is None
    assert authorizer.filter_event("member", backup_op) is backup_op

    plugin_op = {**backup_op, "type": "PLUGIN_INSTALL"}
    assert authorizer.filter_event("plugin-denied", plugin_op) is None

    exposure_op = {**backup_op, "type": "EXPOSURE_APPLY"}
    assert authorizer.filter_event("exposure-denied", exposure_op) is None

    start_op = {**backup_op, "type": "START_SERVER"}
    assert authorizer.filter_event("backup-denied", start_op) is start_op


def test_filter_event_evidence_requires_files_logs() -> None:
    authorizer = _authorizer_with(
        ("ok", _ctx("ok")),
        ("denied", _ctx("denied", denied=["files"])),
    )
    event = {"event_type": "EvidenceCollectedEvent", "server_id": "srv-1"}
    assert authorizer.filter_event("ok", event) is event
    assert authorizer.filter_event("denied", event) is None


def test_filter_event_last_log_lines_redacted_without_console() -> None:
    authorizer = _authorizer_with(
        ("ok", _ctx("ok", role="server_admin", membership_role="server_admin")),
        ("no-console", _ctx("no-console", denied=["console"])),
        ("no-files", _ctx("no-files", denied=["files"])),
    )
    event = {
        "event_type": "ServerStartedEvent",
        "server_id": "srv-1",
        "last_log_lines": ["secret-log"],
    }
    assert authorizer.filter_event("ok", event) is event

    stripped = authorizer.filter_event("no-console", event)
    assert stripped is not None
    assert "last_log_lines" not in stripped
    assert stripped["server_id"] == "srv-1"
    # The caller's payload is not mutated by the redacted copy.
    assert event["last_log_lines"] == ["secret-log"]

    stripped_files = authorizer.filter_event("no-files", event)
    assert stripped_files is not None
    assert "last_log_lines" not in stripped_files


def test_filter_event_operation_log_requires_console_and_files_logs() -> None:
    authorizer = _authorizer_with(
        (
            "ok",
            _ctx("ok", role="server_admin", membership_role="server_admin"),
        ),
        ("no-console", _ctx("no-console", denied=["console"])),
        ("viewer", _ctx("viewer")),
    )
    event = {
        "event_type": "OperationLogEvent",
        "type": "START_SERVER",
        "server_id": "srv-1",
        "operation_id": "op-1",
        "message": "hello",
    }
    assert authorizer.filter_event("ok", event) is event
    assert authorizer.filter_event("no-console", event) is None
    # A plain viewer lacks the mutating console capability combination used
    # for log delivery in this fixture (console is denied by role below).
    viewer_ctx = _ctx("viewer2", denied=["console"])
    authorizer.set_user_context("viewer2", viewer_ctx)
    assert authorizer.filter_event("viewer2", event) is None


def test_filter_event_rejects_inactive_and_db_error_contexts() -> None:
    authorizer = ChannelAuthorizer()
    inactive = _ctx("inactive")
    inactive["is_active"] = False
    authorizer.set_user_context("inactive", inactive)
    errored = _ctx("errored")
    errored["db_error"] = True
    authorizer.set_user_context("errored", errored)
    event = {"event_type": "ServerStartedEvent", "server_id": "srv-1"}
    assert authorizer.filter_event("inactive", event) is None
    assert authorizer.filter_event("errored", event) is None


def test_can_subscribe_broad_channels_are_admin_only() -> None:
    authorizer = _authorizer_with(
        ("admin", {"user_id": "admin", "permissions": ["admin:full"], "is_active": True}),
        ("member", _ctx("member")),
        ("no-console", _ctx("no-console", denied=["console"])),
    )
    assert authorizer.can_subscribe("admin", "server:*") is True
    assert authorizer.can_subscribe("admin", "operation:*") is True
    assert authorizer.can_subscribe("admin", "server:srv-1") is True
    assert authorizer.can_subscribe("admin", "operation:op-1") is True

    assert authorizer.can_subscribe("member", "server:*") is False
    assert authorizer.can_subscribe("member", "operation:*") is False
    assert authorizer.can_subscribe("member", "backup:*") is False
    assert authorizer.can_subscribe("member", "server:srv-1") is True
    assert authorizer.can_subscribe("member", "server:srv-other") is False
    assert authorizer.can_subscribe("member", "operation:op-1") is True
    assert authorizer.can_subscribe("member", "server:srv-1:console") is True
    assert authorizer.can_subscribe("no-console", "server:srv-1:console") is False


@pytest.mark.asyncio
async def test_dispatcher_denied_vs_allowed_delivery_and_storage_redaction() -> None:
    registry = ConnectionRegistry()
    buffer = OfflineMessageBuffer()
    authorizer = _authorizer_with(
        ("allowed", _ctx("allowed")),
        ("denied", _ctx("denied", denied=["backups"])),
    )
    dispatcher = EventDispatcher(registry, buffer, EventBus(), authorizer)

    allowed_ws = _FakeWS()
    denied_ws = _FakeWS()
    await registry.register("c-allowed", allowed_ws)
    await registry.link_user("allowed", "c-allowed")
    await registry.subscribe("c-allowed", "server:srv-1")
    await registry.subscribe("c-allowed", "backup:*")

    await registry.register("c-denied", denied_ws)
    await registry.link_user("denied", "c-denied")
    await registry.subscribe("c-denied", "server:srv-1")
    await registry.subscribe("c-denied", "backup:*")

    await dispatcher.handle(_BackupEvent())

    allowed_frames = [f for f in allowed_ws.frames() if f.get("type") == "event"]
    assert len(allowed_frames) == 1
    assert "storage_path" not in allowed_frames[0]["event"]
    assert allowed_frames[0]["event"]["last_log_lines"] == ["line-a"]
    assert denied_ws.frames() == []


@pytest.mark.asyncio
async def test_dispatcher_strips_last_log_lines_for_console_denied_user() -> None:
    registry = ConnectionRegistry()
    authorizer = _authorizer_with(("no-console", _ctx("no-console", denied=["console"])))
    dispatcher = EventDispatcher(registry, OfflineMessageBuffer(), EventBus(), authorizer)
    ws = _FakeWS()
    await registry.register("c1", ws)
    await registry.link_user("no-console", "c1")
    await registry.subscribe("c1", "server:srv-1")

    class _Started(DomainEvent):
        event_type: str = "ServerStartedEvent"
        server_id: str = "srv-1"
        last_log_lines: list[str] = ["hidden"]

    await dispatcher.handle(_Started())
    frames = [f for f in ws.frames() if f.get("type") == "event"]
    assert len(frames) == 1
    assert "last_log_lines" not in frames[0]["event"]


@pytest.mark.asyncio
async def test_dispatcher_operation_subscription_filters_by_operation_type() -> None:
    registry = ConnectionRegistry()
    authorizer = _authorizer_with(
        ("allowed", _ctx("allowed")),
        ("denied", _ctx("denied", denied=["backups"])),
    )
    dispatcher = EventDispatcher(registry, OfflineMessageBuffer(), EventBus(), authorizer)
    allowed_ws = _FakeWS()
    denied_ws = _FakeWS()
    await registry.register("c-allowed", allowed_ws)
    await registry.link_user("allowed", "c-allowed")
    await registry.subscribe("c-allowed", "operation:op-9")
    await registry.register("c-denied", denied_ws)
    await registry.link_user("denied", "c-denied")
    await registry.subscribe("c-denied", "operation:op-9")

    await dispatcher.handle(
        OperationStartedEvent(
            operation_id="op-9",
            event_seq=1,
            type="BACKUP_RESTORE",
            target_type="server",
            target_id="srv-1",
            server_id="srv-1",
        )
    )
    assert len([f for f in allowed_ws.frames() if f.get("type") == "event"]) == 1
    assert denied_ws.frames() == []


@pytest.mark.asyncio
async def test_dispatcher_offline_buffer_redacts_and_skips_denied() -> None:
    registry = ConnectionRegistry()
    buffer = OfflineMessageBuffer()
    authorizer = _authorizer_with(
        ("allowed", _ctx("allowed")),
        ("denied", _ctx("denied", denied=["backups"])),
        ("no-console", _ctx("no-console", denied=["console"])),
    )
    dispatcher = EventDispatcher(registry, buffer, EventBus(), authorizer)
    for user_id in ("allowed", "denied", "no-console"):
        await registry.bind_user_channel(user_id, "server:srv-1")
        await registry.bind_user_channel(user_id, "backup:*")

    await dispatcher.handle(_BackupEvent())

    allowed_pending = buffer.get_pending("allowed")
    assert len(allowed_pending) == 1
    assert "storage_path" not in allowed_pending[0].data["event"]

    assert buffer.get_pending("denied") == []

    no_console_pending = buffer.get_pending("no-console")
    assert len(no_console_pending) == 1
    assert "last_log_lines" not in no_console_pending[0].data["event"]
    assert "storage_path" not in no_console_pending[0].data["event"]


@pytest.mark.asyncio
async def test_dispatcher_operation_log_uses_db_type_and_requires_log_caps() -> None:
    assert database._session_factory is not None
    async with database._session_factory() as session:
        session.add(
            OperationModel(
                id="op-log-1",
                type="BACKUP_RESTORE",
                target_type="server",
                target_id="srv-1",
                actor_id="allowed",
                status="RUNNING",
            )
        )
        await session.commit()

    registry = ConnectionRegistry()
    buffer = OfflineMessageBuffer()
    authorizer = _authorizer_with(
        (
            "log-ok",
            _ctx("log-ok", role="server_admin", membership_role="server_admin"),
        ),
        ("backup-denied", _ctx("backup-denied", denied=["backups"])),
    )
    dispatcher = EventDispatcher(registry, buffer, EventBus(), authorizer)
    ok_ws = _FakeWS()
    denied_ws = _FakeWS()
    await registry.register("c-ok", ok_ws)
    await registry.link_user("log-ok", "c-ok")
    await registry.subscribe("c-ok", "operation:op-log-1")
    await registry.register("c-denied", denied_ws)
    await registry.link_user("backup-denied", "c-denied")
    await registry.subscribe("c-denied", "operation:op-log-1")

    await dispatcher.handle(
        OperationLogEvent(
            operation_id="op-log-1",
            event_seq=2,
            server_id="srv-1",
            message="progress",
        )
    )
    await dispatcher.handle(
        OperationStepEvent(
            operation_id="op-log-1",
            event_seq=3,
            server_id="srv-1",
            step_id="step-1",
            sequence=1,
            status="RUNNING",
        )
    )

    ok_events = [f["event"] for f in ok_ws.frames() if f.get("type") == "event"]
    assert [e["event_type"] for e in ok_events] == [
        "OperationLogEvent",
        "OperationStepEvent",
    ]
    assert all(e["type"] == "BACKUP_RESTORE" for e in ok_events)
    assert denied_ws.frames() == []


@pytest.mark.asyncio
async def test_reconnect_drain_filters_denied_buffered_event() -> None:
    registry = ConnectionRegistry()
    buffer = OfflineMessageBuffer()
    authorizer = _authorizer_with(("member", _ctx("member", denied=["backups"])))
    authenticator = WSAuthenticator()
    handler = WSConnectionHandler(registry, authenticator, authorizer, buffer, WSRateLimiter())

    buffer.add(
        "member",
        BufferedMessage(
            data={
                "type": "event",
                "event": {
                    "event_type": "BackupCompletedEvent",
                    "server_id": "srv-1",
                    "storage_path": "/private/pkg",
                },
            },
            timestamp=time.time(),
            channels=["backup:*", "server:srv-1"],
        ),
    )
    ws = _FakeWS()
    await registry.register("c-new", ws)
    await registry.link_user("member", "c-new")
    authenticator.register_connection("c-new", "member")
    await handler._send_pending_events("c-new", "member")
    assert buffer.get_pending("member") == []
    assert [f for f in ws.frames() if f.get("type") == "state_sync"] == []


@pytest.mark.asyncio
async def test_reconnect_drain_delivers_allowed_buffered_event() -> None:
    registry = ConnectionRegistry()
    buffer = OfflineMessageBuffer()
    authorizer = _authorizer_with(("member", _ctx("member")))
    authenticator = WSAuthenticator()
    handler = WSConnectionHandler(registry, authenticator, authorizer, buffer, WSRateLimiter())

    buffer.add(
        "member",
        BufferedMessage(
            data={
                "type": "event",
                "event": {"event_type": "ServerStartedEvent", "server_id": "srv-1"},
            },
            timestamp=time.time(),
            channels=["server:srv-1"],
        ),
    )
    ws = _FakeWS()
    await registry.register("c-new", ws)
    await registry.link_user("member", "c-new")
    authenticator.register_connection("c-new", "member")
    await handler._send_pending_events("c-new", "member")
    sync = [f for f in ws.frames() if f.get("type") == "state_sync"]
    assert len(sync) == 1
    assert sync[0]["events"][0]["event"]["server_id"] == "srv-1"
    assert buffer.get_pending("member") == []
