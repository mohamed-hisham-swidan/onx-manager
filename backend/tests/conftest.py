import asyncio
import contextlib
import os
import shutil
import uuid
from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

import app.modules.activity.infrastructure.models  # noqa: F401
import app.modules.auth.infrastructure.models  # noqa: F401
import app.modules.backup.infrastructure.models  # noqa: F401
import app.modules.exposure.infrastructure.models  # noqa: F401
import app.modules.health.infrastructure.models  # noqa: F401
import app.modules.monitoring.infrastructure.models  # noqa: F401
import app.modules.plugin.infrastructure.models  # noqa: F401
import app.modules.server.infrastructure.models  # noqa: F401
import app.modules.versioning.infrastructure.models  # noqa: F401
from app.core.command_bus import CommandBus
from app.core.event_bus import EventBus
from app.core.exceptions import MCSError
from app.core.idempotency import InMemoryIdempotencyStore
from app.core.persistence.base import Base
from app.core.persistence.db import database
from app.core.query_bus import QueryBus


@pytest.fixture(scope="session")
def _template_db_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Create the full SQLite schema once per pytest session for fast per-test cloning."""
    pid = os.getpid()
    tpl_dir = tmp_path_factory.mktemp(f"db_template_{pid}")
    tpl_path = tpl_dir / f"template_{pid}.db"
    sync_engine = create_engine(f"sqlite:///{tpl_path.as_posix()}", echo=False)
    try:
        Base.metadata.create_all(sync_engine)
    finally:
        sync_engine.dispose()
    return tpl_path


@pytest_asyncio.fixture(autouse=True)
async def _isolate_db_autouse(
    request: pytest.FixtureRequest,
) -> AsyncGenerator[None, None]:
    old_engine = database._engine
    old_factory = database._session_factory

    if request.node.get_closest_marker("no_isolated_db"):
        try:
            yield
        finally:
            database._engine = old_engine
            database._session_factory = old_factory
        return

    _template_db_path = request.getfixturevalue("_template_db_path")
    test_db = _template_db_path.parent / f"test_{os.getpid()}_{uuid.uuid4().hex}.db"
    shutil.copyfile(_template_db_path, test_db)
    engine = create_async_engine(f"sqlite+aiosqlite:///{test_db.as_posix()}", echo=False)
    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    database._engine = engine
    database._session_factory = factory

    try:
        yield
    finally:
        await engine.dispose()
        await asyncio.sleep(0)
        database._engine = old_engine
        database._session_factory = old_factory
        for suffix in ("", "-wal", "-shm"):
            p = Path(f"{test_db}{suffix}")
            if p.exists():
                with contextlib.suppress(OSError):
                    p.unlink()


@pytest_asyncio.fixture
async def init_test_db() -> AsyncGenerator[None, None]:
    """Compatibility fixture for tests requesting init_test_db explicitly."""
    yield


_ORIGINAL_OS_KILL = os.kill
_ORIGINAL_OS_KILLPG = getattr(os, "killpg", None)


def _is_descendant_pid(target_pid: int) -> bool:
    if not isinstance(target_pid, int) or target_pid <= 0:
        return False
    try:
        import psutil

        current_proc = psutil.Process()
        children = current_proc.children(recursive=True)
        return target_pid in {p.pid for p in children}
    except Exception:
        return False


def _is_descendant_pgid(target_pgid: int) -> bool:
    if not isinstance(target_pgid, int) or target_pgid <= 0:
        return False
    try:
        import psutil

        current_proc = psutil.Process()
        for p in current_proc.children(recursive=True):
            try:
                if os.getpgid(p.pid) == target_pgid or p.pid == target_pgid:
                    return True
            except OSError:
                pass
        return False
    except Exception:
        return False


@pytest.fixture(autouse=True)
def _guard_real_signals(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Hermetic signal safety guard preventing tests from sending real signals to non-children.

    Behavior & Safety Notes:
    - Wraps `os.kill` and `os.killpg` during tests; allows signaling only if the target
      PID/PGID is a verified descendant of the current pytest process (via psutil).
    - If targeting an unrelated/non-child process, raises `AssertionError` (not `OSError`).
    - Win32 residual: The `ctypes.windll.kernel32.TerminateProcess` path in `process_utils.py`
      (`platform_force_kill`) is platform-native on Windows and is not intercepted by this
      POSIX-focused `os.kill` wrapper.
    """
    if request.node.get_closest_marker("allow_real_signals"):
        return

    def safe_kill(pid: int, sig: int) -> None:
        if _is_descendant_pid(pid):
            return _ORIGINAL_OS_KILL(pid, sig)
        raise AssertionError(f"real os.kill({pid}, {sig}) blocked in tests")

    def safe_killpg(pgid: int, sig: int) -> None:
        if _is_descendant_pgid(pgid):
            if _ORIGINAL_OS_KILLPG is not None:
                return _ORIGINAL_OS_KILLPG(pgid, sig)
            return None
        raise AssertionError(f"real os.killpg({pgid}, {sig}) blocked in tests")

    monkeypatch.setattr(os, "kill", safe_kill)
    if hasattr(os, "killpg"):
        monkeypatch.setattr(os, "killpg", safe_killpg)


@pytest.fixture(autouse=True)
def _sandbox_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    backend_dir = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(backend_dir)


@pytest.fixture(autouse=True)
def _sandbox_servers_data_dir(tmp_path: os.PathLike) -> None:
    old_val = os.environ.get("MCS_SERVERS_DATA_DIR")
    test_servers_dir = os.path.join(str(tmp_path), "test_servers")
    os.makedirs(test_servers_dir, exist_ok=True)
    os.environ["MCS_SERVERS_DATA_DIR"] = test_servers_dir
    yield
    if old_val is not None:
        os.environ["MCS_SERVERS_DATA_DIR"] = old_val
    else:
        os.environ.pop("MCS_SERVERS_DATA_DIR", None)


@pytest.fixture(autouse=True)
def _isolate_backup_storage_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ONX_BACKUP_STORAGE_PATH", str(backup_dir))
    monkeypatch.setenv("MCS_BACKUP_STORAGE_PATH", str(backup_dir))


@pytest.fixture(autouse=True)
def _isolate_live_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate settings_store to a per-test temporary YAML so tests never mutate host config."""
    from app.core import settings_store

    test_yaml = tmp_path / "settings.yaml"
    monkeypatch.setattr(settings_store, "_SETTINGS_FILE", test_yaml)
    monkeypatch.setattr(settings_store, "_live", None)
    settings_store.init_settings_store(test_yaml)
    yield
    monkeypatch.setattr(settings_store, "_live", None)


@pytest.fixture(autouse=True)
def _isolate_bootstrap_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Isolate bootstrap token state and default token file path per test."""
    from app.core import bootstrap_token as bootstrap_token_mod

    monkeypatch.setattr(bootstrap_token_mod, "_DEFAULT_CONFIG_DIR", tmp_path / "config")
    bootstrap_token_mod.reset_bootstrap_token_manager()
    yield
    bootstrap_token_mod.reset_bootstrap_token_manager(unlink_file=True)


@pytest_asyncio.fixture(autouse=True)
async def _close_http_client_autouse() -> AsyncGenerator[None, None]:
    """Ensure the shared aiohttp ClientSession is closed after every test."""
    from app.core.http_client import close_http_client

    yield
    await close_http_client()


@pytest_asyncio.fixture
async def command_bus() -> CommandBus:
    return CommandBus()


@pytest_asyncio.fixture
async def query_bus() -> QueryBus:
    return QueryBus()


@pytest_asyncio.fixture
async def event_bus() -> EventBus:
    return EventBus()


@pytest_asyncio.fixture
async def idempotency_store() -> InMemoryIdempotencyStore:
    return InMemoryIdempotencyStore()


class MockHandler:
    def __init__(self) -> None:
        self.calls: list[object] = []
        self.raise_error: type[MCSError] | None = None

    async def __call__(self, message: object) -> Any:
        self.calls.append(message)
        if self.raise_error:
            raise self.raise_error("mock error")
        return {"handled": True}


@pytest.fixture(autouse=True)
def _init_stub_task_queue() -> None:
    """Ensure get_task_queue() is always available in tests.

    Production initializes a real InProcessQueue at startup; the test
    environment does not, so the backup create handler would raise
    'TaskQueue not initialized'. A no-op stub keeps the success path green.
    """
    from app.tasks.base import TaskQueue, TaskStatus
    from app.tasks.queue import init_task_queue

    class StubTaskQueue(TaskQueue):
        async def enqueue(self, _name: str, _params: dict | None = None, _delay: int = 0) -> str:
            return "stub-task-id"

        async def cancel(self, _task_id: str) -> bool:
            return True

        async def get_status(self, _task_id: str) -> TaskStatus:
            return TaskStatus.PENDING

        async def get_result(self, _task_id: str) -> object:
            return None

    init_task_queue(StubTaskQueue())
    yield
    init_task_queue(StubTaskQueue())


@pytest.fixture
def mock_os_killpg():
    """Scoped mock for os.killpg that safely resolves on Windows where os.killpg does not exist."""
    from unittest.mock import patch

    with patch("os.killpg", create=True) as mock_killpg:
        yield mock_killpg


class UnexpectedOutboundHttpError(BaseException):
    """Raised when a hermetic test attempts a real external HTTP request.

    Inherits from BaseException so provider ``except Exception:`` retry loops
    cannot catch it and silently burn 1+2+4s backoff sleeps.
    """


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "testserver", "test"})


def _is_loopback_url(raw_url: object) -> bool:
    from urllib.parse import urlparse

    text = str(raw_url or "")
    parsed = urlparse(text)
    host = (parsed.hostname or "").lower()
    return host in _LOOPBACK_HOSTS or host.endswith(".localhost")


@pytest.fixture(autouse=True)
def _block_unexpected_outbound_http(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail fast on unexpected external HTTP in normal suites.

    Loopback/ASGI/mocked transports remain allowed. Opt out only via
    ``@pytest.mark.allow_outbound_http`` or ``ONX_ALLOW_OUTBOUND_HTTP=1``.
    """
    if os.environ.get("ONX_ALLOW_OUTBOUND_HTTP") == "1" or request.node.get_closest_marker(
        "allow_outbound_http"
    ):
        return

    try:
        import aiohttp

        real_aiohttp_request = aiohttp.ClientSession._request

        async def _guarded_aiohttp_request(
            self: Any, method: str, str_or_url: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if not _is_loopback_url(str_or_url):
                raise UnexpectedOutboundHttpError(
                    f"Unexpected outbound aiohttp {method} to {str_or_url!s} in hermetic test"
                )
            return await real_aiohttp_request(self, method, str_or_url, *args, **kwargs)

        monkeypatch.setattr(aiohttp.ClientSession, "_request", _guarded_aiohttp_request)
    except ImportError:
        pass

    try:
        import httpx

        real_async_send = httpx.AsyncClient._send_single_request
        real_sync_send = httpx.Client._send_single_request

        async def _guarded_httpx_async(self: Any, req: Any) -> Any:
            if isinstance(getattr(self, "_transport", None), httpx.AsyncHTTPTransport) and (
                not _is_loopback_url(req.url)
            ):
                raise UnexpectedOutboundHttpError(
                    f"Unexpected outbound httpx {req.method} to {req.url!s} in hermetic test"
                )
            return await real_async_send(self, req)

        def _guarded_httpx_sync(self: Any, req: Any) -> Any:
            if isinstance(getattr(self, "_transport", None), httpx.HTTPTransport) and (
                not _is_loopback_url(req.url)
            ):
                raise UnexpectedOutboundHttpError(
                    f"Unexpected outbound httpx {req.method} to {req.url!s} in hermetic test"
                )
            return real_sync_send(self, req)

        monkeypatch.setattr(httpx.AsyncClient, "_send_single_request", _guarded_httpx_async)
        monkeypatch.setattr(httpx.Client, "_send_single_request", _guarded_httpx_sync)
    except ImportError:
        pass
