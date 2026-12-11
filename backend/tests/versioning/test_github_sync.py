"""Consolidated GitHub sync test suite.

Covers:
1. Git hardening, credential injection (PAT / SSH), secret redaction, and
   ``.gitattributes`` scrubbing.
2. GitHub secret vault (KEK env/file, anti-transplant AAD, tamper detection,
   deploy keypair, webhook HMAC, ORM helpers) and fenced ``RepoWriteLock``.
3. ``GitHubSyncService`` unit behavior (Simple-mode guard, remote URL/auth
   validation, remote error classification, force-push denial, webhook
   fail-closed/enqueue/dedupe/redelivery/size-limit, DTO secret hygiene).
4. ``GitHubSyncService`` engine integration against a real bare Git remote and
   local Smart HTTP ``git-http-backend`` server.
5. FastAPI GitHub sync routes, public webhook endpoint, activity log
   persistence, and RBAC enforcement.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import shlex
import stat
import subprocess
import threading
import time
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import unquote, urlsplit

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text

from app.core.config import AppSettings
from app.core.event_bus import EventBus, EventHandler
from app.core.exceptions import (
    ConflictError,
    DirtyWorktreeError,
    FencingTokenMismatchError,
    GitCommandError,
    GitConfigurationError,
    GitHubAuthFailedError,
    GitHubPushRejectedError,
    GitRemoteUrlError,
    GitTimeoutError,
    InvalidValueError,
    MasterKekVersionMismatchError,
    MCSError,
    NonFastForwardMainError,
    ServerModeVersioningDisabledError,
    ValidationError,
    WebhookSignatureError,
)
from app.core.host_state import HostStateLayout, ensure_host_state_layout
from app.core.persistence.db import database
from app.modules.operations.application.services.operation_service import (
    OperationService,
    get_operation_service,
    reset_operation_service,
)
from app.modules.operations.domain.enums import OperationStatus, OperationType
from app.modules.operations.infrastructure.models import OperationModel
from app.modules.versioning.application.github_sync_service import (
    GeneratedDeployKeyResult,
    GitHubConnectionStatus,
    GitHubSyncService,
    classify_git_remote_error,
)
from app.modules.versioning.application.lockfile_service import LockfileService
from app.modules.versioning.application.repo_lease import RepoLeaseTimeoutError
from app.modules.versioning.domain.events import (
    GitHubConnectedEvent,
    GitHubCredentialsRotatedEvent,
    GitHubDisconnectedEvent,
    GitHubPushedEvent,
    GitHubSyncedEvent,
    GitHubWebhookReceivedEvent,
)
from app.modules.versioning.domain.lockfile import LoaderRef, LockfileV21
from app.modules.versioning.infrastructure.clean_export import (
    CleanExportRequest,
    CleanExportService,
)
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    GITATTRIBUTES_RELPATH,
    PANEL_GITATTRIBUTES_CONTENT,
    GitRepositoryService,
    scrub_gitattributes,
)
from app.modules.versioning.infrastructure.git_runner import (
    GIT_HARDENING_OVERRIDES,
    GitCredentials,
    GitRunner,
    redact_secrets,
)
from app.modules.versioning.infrastructure.git_save_commit import GitSaveCommitService
from app.modules.versioning.infrastructure.github_sync_repository import (
    SQLGitHubSyncRepository,
)
from app.modules.versioning.infrastructure.github_vault import (
    PURPOSE_PAT,
    PURPOSE_SSH_DEPLOY_KEY,
    PURPOSE_WEBHOOK_SECRET,
    EncryptedSecretEnvelope,
    apply_credential_to_connection,
    apply_webhook_secret_to_connection,
    assert_valid_webhook_signature,
    clear_webhook_secret_on_connection,
    compute_ssh_public_key_fingerprint,
    decrypt_connection_credential,
    decrypt_connection_webhook_secret,
    decrypt_github_secret,
    encrypt_github_secret,
    generate_ed25519_deploy_keypair,
    generate_webhook_secret,
    make_credential_hint,
    verify_github_webhook_signature,
)
from app.modules.versioning.infrastructure.models import (
    GitHubWebhookDeliveryModel,
    ServerBranchModel,
    ServerCommitModel,
    ServerGitHubConnectionModel,
)
from app.modules.versioning.infrastructure.repo_write_lock import RepoWriteLock
from tests.helpers import (
    build_test_app,
    open_test_client,
    seed_admin_header,
    seed_api_key,
    seed_membership,
    seed_server,
    seed_system_state,
    seed_user,
)

# ---------------------------------------------------------------------------
# Constants & platform markers
# ---------------------------------------------------------------------------

_POSIX_ONLY = pytest.mark.skipif(
    os.name != "posix",
    reason=(
        "GitHub sync, Git hardening, and secret vault require a POSIX host; Windows = Simple-only"
    ),
)

KEK_BYTES = bytes.fromhex("a5" * 32)
KEK_HEX = KEK_BYTES.hex()
HTTP_BACKEND = Path("/usr/lib/git-core/git-http-backend")
REMOTE_URL = "https://github.com/octo/mc-server.git"

HARDEN_SERVER_ID = "srv-git-harden"
UNIT_ADVANCED_SERVER = "srv-advanced"
UNIT_SIMPLE_SERVER = "srv-simple"
UNIT_OTHER_SERVER = "srv-other"
ENGINE_SERVER_ID = "srv-gh"
API_SERVER_ID = "srv-gh-api"

API_VERSIONING = f"/api/v1/servers/{API_SERVER_ID}/versioning"
API_ACTIVITY = f"/api/v1/servers/{API_SERVER_ID}/activity"
API_WEBHOOK_PATH = f"/api/v1/webhooks/github/{API_SERVER_ID}"

UNIT_PAT = "ghp_unitsecret1234567890abcdef"
UNIT_WEBHOOK_SECRET = "whsec_" + "b" * 40
ENGINE_TOKEN = "ghp_integration_valid_token_0001"
ENGINE_WEBHOOK_SECRET = "integration-webhook-secret-" + "c" * 32
API_TOKEN = "ghp_api_valid_token_0001"
API_REPLACEMENT_TOKEN = "ghp_api_replacement_token_0002"
API_WEBHOOK_SECRET = "api-initial-webhook-secret-" + "a" * 24

_GIT_IDENTITY = (
    "-c",
    "user.name=ONX Test",
    "-c",
    "user.email=onx-test@example.invalid",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
)

_GITHUB_EVENT_TYPES = (
    GitHubConnectedEvent,
    GitHubDisconnectedEvent,
    GitHubCredentialsRotatedEvent,
    GitHubSyncedEvent,
    GitHubPushedEvent,
    GitHubWebhookReceivedEvent,
)


# ---------------------------------------------------------------------------
# Shared helpers & real Git / Smart HTTP test infrastructure
# ---------------------------------------------------------------------------


def _setup_kek(monkeypatch: pytest.MonkeyPatch, kek_hex: str = KEK_HEX) -> None:
    monkeypatch.delenv("ONX_MASTER_KEK_FILE", raising=False)
    monkeypatch.setenv("ONX_MASTER_KEK", kek_hex)


def _write_file(root: Path, relpath: str, data: str | bytes) -> None:
    path = root / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)


def _empty_lockfile() -> LockfileV21:
    return LockfileV21(
        format=2,
        mc="1.20.4",
        loader=LoaderRef(id="paper", version="499"),
        base_overrides={},
        files=(),
    )


def _write_server_tree(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "server.properties").write_text(
        "motd=GitHubSync\nrcon.password=super-secret\nrcon.port=25600\n",
        encoding="utf-8",
    )
    (root / "server.jar").write_bytes(b"jar")
    (root / "world").mkdir(exist_ok=True)
    (root / "world" / "level.dat").write_bytes(b"level-data")
    (root / "ops.json").write_text("[]", encoding="utf-8")


def _git(
    args: list[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    isolated_env: bool = False,
) -> subprocess.CompletedProcess[str]:
    env = None
    if isolated_env:
        env = dict(os.environ)
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd is not None else None,
        check=check,
        capture_output=True,
        env=env,
        text=True,
    )


def _ref_sha(repo: Path, ref: str) -> str | None:
    result = _git(["-C", str(repo), "rev-parse", "--verify", "--quiet", ref], check=False)
    return result.stdout.strip() or None


def _commit_worktree(worktree: Path, relpath: str, content: bytes, message: str) -> str:
    target = worktree / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    _git(["add", "--", relpath], cwd=worktree)
    _git([*_GIT_IDENTITY, "commit", "-m", message], cwd=worktree)
    return _git(["rev-parse", "HEAD"], cwd=worktree).stdout.strip()


def _signature(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _webhook_body(ref: str, before: str, after: str) -> bytes:
    return json.dumps(
        {
            "ref": ref,
            "before": before,
            "after": after,
            "repository": {"full_name": "octo/mc-server"},
        }
    ).encode("utf-8")


def _non_canonical_webhook_body(ref: str, before: str, after: str) -> bytes:
    # Deliberately non-canonical raw JSON: whitespace and unsorted keys prove
    # HMAC verification covers the exact bytes GitHub sent.
    return (
        b"{\n"
        b'  "repository": {"full_name": "octo/mc-server"},\n'
        b'  "after":"' + after.encode("utf-8") + b'",\n'
        b'  "before" : "' + before.encode("utf-8") + b'",\n'
        b'  "ref":"' + ref.encode("utf-8") + b'"\n'
        b"}\n"
    )


def _push_payload(*, ref: str = "refs/heads/main", after: str = "a" * 40) -> bytes:
    return _webhook_body(ref, "b" * 40, after)


def _command_error(stderr: str) -> GitCommandError:
    return GitCommandError("Git command failed", stderr=stderr)


def _assert_no_secret_bytes(data: bytes, secrets: tuple[str, ...]) -> None:
    for secret in secrets:
        assert secret.encode("utf-8") not in data


def _assert_no_secret_config_bytes(data: bytes, secrets: tuple[str, ...]) -> None:
    _assert_no_secret_bytes(data, secrets)
    assert b"credential.helper" not in data
    assert b"PRIVATE KEY" not in data


def _assert_no_secret_error(error: MCSError, *forbidden: str) -> None:
    rendered = f"{error.message}\n{error.details!r}\n{error!s}\n{error!r}"
    for value in forbidden:
        assert value not in rendered, "secret material leaked in exception"


def _make_runner(tmp_path: Path) -> GitRunner:
    repo = tmp_path / "repo"
    repo.mkdir()
    cfg_parent = tmp_path / "state"
    cfg_parent.mkdir()
    return GitRunner(repo_path=repo, config_path=cfg_parent / "gitconfig")


def _init_hardened_repo(tmp_path: Path) -> tuple[HostStateLayout, Path, Path, str]:
    settings = AppSettings(
        host_state_dir=str(tmp_path / "host-state"),
        servers_data_dir=str(tmp_path / "servers"),
    )
    layout = ensure_host_state_layout(settings)
    root = tmp_path / "servers" / HARDEN_SERVER_ID
    root.mkdir(parents=True)
    _write_file(
        root,
        "server.properties",
        "#Minecraft server properties\r\nmotd=Hello\r\nserver-port=25565\r\nonline-mode=true\r\n",
    )
    _write_file(root, "config/app.yml", "enabled: true\n")
    _write_file(root, "plugins/sample/config.yml", "key: value\n")
    _write_file(root, "server-icon.png", b"\x89PNG\r\n\x1a\npng")

    result = GitRepositoryService(layout).initialize(HARDEN_SERVER_ID, root, _empty_lockfile())
    GitBranchService(layout).create_branch(HARDEN_SERVER_ID, root, "dev")
    worktree = root / ".onx" / "worktrees" / "dev"
    return layout, root, worktree, result.main_sha


class _LoopbackGitRunner(GitRunner):
    """Production GitRunner plus one loopback URL rewrite for local Smart HTTP."""

    def __init__(self, *args: object, rewrite_port: int, **kwargs: object) -> None:
        self._rewrite_port = rewrite_port
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]

    def _override_args(self) -> list[str]:
        args = list(super()._override_args())
        args.extend(
            (
                "-c",
                f"url.http://127.0.0.1:{self._rewrite_port}/.insteadOf=https://github.com/",
            )
        )
        return args


class _FetchGate:
    def __init__(self) -> None:
        self.enabled = False
        self.started = threading.Event()
        self.release = threading.Event()


class _GatedLoopbackRunner(_LoopbackGitRunner):
    """Loopback runner with a test-only fetch gate to prove async webhook dispatch."""

    def __init__(self, *args: Any, gate: _FetchGate, **kwargs: Any) -> None:
        self._gate = gate
        super().__init__(*args, **kwargs)

    def run(self, *args: Any, **kwargs: Any) -> Any:
        if self._gate.enabled and args and args[0] == "fetch":
            self._gate.started.set()
            self._gate.release.wait(timeout=30.0)
        return super().run(*args, **kwargs)


@dataclass
class _SmartHTTPState:
    project_root: Path
    valid_tokens: set[str] = field(default_factory=set)
    read_only_tokens: set[str] = field(default_factory=set)
    revoked_tokens: set[str] = field(default_factory=set)
    request_log: list[tuple[str, str, bool]] = field(default_factory=list)
    missing_auth: int = 0
    receive_pack_denied: int = 0


def _make_smart_http_handler(state: _SmartHTTPState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "GitHubTest/1.0"

        def log_message(self, *args: object) -> None:
            del args

        def do_GET(self) -> None:  # noqa: N802
            self._handle()

        def do_POST(self) -> None:  # noqa: N802
            self._handle()

        def _token(self) -> str | None:
            header = self.headers.get("Authorization") or ""
            if not header.startswith("Basic "):
                return None
            try:
                decoded = base64.b64decode(header[len("Basic ") :]).decode("utf-8")
            except (ValueError, UnicodeDecodeError):
                return None
            _username, separator, password = decoded.partition(":")
            if not separator:
                return None
            return password or None

        def _empty(self, status: int, *, authenticate: bool = False) -> None:
            self.send_response(status)
            if authenticate:
                self.send_header("WWW-Authenticate", 'Basic realm="GitHubTest"')
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            token = self._token()
            is_receive_pack = "/git-receive-pack" in self.path
            state.request_log.append((self.command, self.path, token is not None))
            if token is None:
                state.missing_auth += 1
                self._empty(401, authenticate=True)
                return
            if token in state.revoked_tokens or token not in state.valid_tokens:
                self._empty(401, authenticate=True)
                return
            if is_receive_pack and token in state.read_only_tokens:
                state.receive_pack_denied += 1
                self._empty(403)
                return

            split = urlsplit(self.path)
            env = os.environ.copy()
            env.update(
                {
                    "GIT_PROJECT_ROOT": str(state.project_root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
                    "PATH_INFO": unquote(split.path),
                    "QUERY_STRING": split.query,
                    "REQUEST_METHOD": self.command,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "REMOTE_ADDR": self.client_address[0],
                    "REMOTE_USER": "x-access-token",
                    "AUTH_TYPE": "Basic",
                    "SERVER_NAME": "127.0.0.1",
                    "SERVER_PORT": str(self.server.server_port),
                    "SERVER_PROTOCOL": "HTTP/1.1",
                    "SERVER_SOFTWARE": "ONX-GitHub-Test",
                    "GATEWAY_INTERFACE": "CGI/1.1",
                }
            )
            completed = subprocess.run(
                [str(HTTP_BACKEND)],
                input=body,
                capture_output=True,
                env=env,
                check=False,
            )
            header_blob, separator, payload = completed.stdout.partition(b"\r\n\r\n")
            status = 200
            headers: list[tuple[str, str]] = []
            if separator:
                lines = header_blob.split(b"\r\n")
                if lines and lines[0].lower().startswith(b"status:"):
                    status = int(lines[0].split()[1])
                    lines = lines[1:]
                for line in lines:
                    name, colon, value = line.partition(b":")
                    if colon:
                        headers.append(
                            (name.decode("latin-1").strip(), value.decode("latin-1").strip())
                        )
            else:
                payload = completed.stdout

            self.send_response(status)
            for name, value in headers:
                if name.lower() in ("content-length", "connection", "status"):
                    continue
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            if payload:
                self.wfile.write(payload)

    return Handler


class _SmartHTTPServer:
    def __init__(self, project_root: Path) -> None:
        assert HTTP_BACKEND.is_file(), f"missing {HTTP_BACKEND}"
        self.state = _SmartHTTPState(project_root=project_root)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _make_smart_http_handler(self.state))
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _SmartHTTPServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


class _RemoteRepo:
    """Helper that advances a bare remote through a real Git clone."""

    def __init__(self, bare: Path, workdir: Path) -> None:
        self.bare = bare
        self.workdir = workdir

    def _ensure_clone(self) -> None:
        if not (self.workdir / ".git").exists():
            _git(["clone", str(self.bare), str(self.workdir)])
        _git(["fetch", "origin", "--prune"], cwd=self.workdir)

    def _commit(self, relpath: str, content: bytes, message: str) -> str:
        target = self.workdir / relpath
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        _git(["add", "--", relpath], cwd=self.workdir)
        _git([*_GIT_IDENTITY, "commit", "-m", message], cwd=self.workdir)
        return _git(["rev-parse", "HEAD"], cwd=self.workdir).stdout.strip()

    def advance_main(self, relpath: str, content: bytes, message: str) -> str:
        self._ensure_clone()
        _git(["checkout", "-B", "main", "origin/main"], cwd=self.workdir)
        sha = self._commit(relpath, content, message)
        _git(["push", "origin", "main"], cwd=self.workdir)
        return sha

    def advance_branch(self, branch: str, relpath: str, content: bytes, message: str) -> str:
        self._ensure_clone()
        _git(["checkout", "-B", branch, f"origin/{branch}"], cwd=self.workdir)
        sha = self._commit(relpath, content, message)
        _git(["push", "origin", branch], cwd=self.workdir)
        return sha

    def create_branch(
        self, branch: str, start: str, relpath: str, content: bytes, message: str
    ) -> str:
        self._ensure_clone()
        _git(["checkout", "-B", branch, f"origin/{start}"], cwd=self.workdir)
        sha = self._commit(relpath, content, message)
        _git(["push", "origin", branch], cwd=self.workdir)
        return sha


class _EventRecorder(EventHandler):
    def __init__(self) -> None:
        self.events: list[object] = []

    async def handle(self, event: object) -> None:
        self.events.append(event)


def _init_bare_remote(tmp_path: Path) -> tuple[Path, Path]:
    remote_root = tmp_path / "remote-root"
    remote_bare = remote_root / "octo" / "mc-server.git"
    remote_bare.parent.mkdir(parents=True)
    _git(["init", "--bare", "--initial-branch=main", str(remote_bare)])
    _git(["-C", str(remote_bare), "config", "http.receivepack", "true"])
    return remote_root, remote_bare


@dataclass
class _UnitHarness:
    layout: HostStateLayout
    server_root: Path
    event_bus: EventBus
    recorder: _EventRecorder
    service: GitHubSyncService
    dispatcher_calls: list[tuple[str, str, str]] = field(default_factory=list)


@pytest_asyncio.fixture
async def sync_unit_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_UnitHarness]:
    _setup_kek(monkeypatch)
    settings = AppSettings(
        host_state_dir=str(tmp_path / "host-state"),
        servers_data_dir=str(tmp_path / "servers"),
    )
    layout = ensure_host_state_layout(settings)
    server_root = tmp_path / "server"
    server_root.mkdir()

    await seed_server(
        UNIT_ADVANCED_SERVER,
        "advanced",
        server_root,
        server_type="vanilla",
        minecraft_version="1.20.4",
        mode="advanced",
    )
    await seed_server(
        UNIT_SIMPLE_SERVER,
        "simple",
        server_root,
        server_type="vanilla",
        minecraft_version="1.20.4",
        mode="simple",
    )
    await seed_server(
        UNIT_OTHER_SERVER,
        "other",
        server_root,
        server_type="vanilla",
        minecraft_version="1.20.4",
        mode="advanced",
    )

    event_bus = EventBus()
    recorder = _EventRecorder()
    for event_type in _GITHUB_EVENT_TYPES:
        event_bus.subscribe(event_type.__name__, recorder)
    for github_event_type in ("push", "create", "delete", "ping"):
        event_bus.subscribe(github_event_type, recorder)

    dispatcher_calls: list[tuple[str, str, str]] = []

    async def dispatcher(server_id: str, operation_id: str, delivery_id: str) -> None:
        dispatcher_calls.append((server_id, operation_id, delivery_id))

    service = GitHubSyncService(
        layout,
        session_factory=database.session_factory,
        event_bus=event_bus,
        operation_service=OperationService(event_bus=event_bus),
        webhook_sync_dispatcher=dispatcher,
    )
    try:
        yield _UnitHarness(
            layout=layout,
            server_root=server_root,
            event_bus=event_bus,
            recorder=recorder,
            service=service,
            dispatcher_calls=dispatcher_calls,
        )
    finally:
        with suppress(Exception):
            service._get_repo_write_lock().close()


async def _seed_unit_connection(
    *,
    server_id: str = UNIT_ADVANCED_SERVER,
    webhook_secret: str | None = UNIT_WEBHOOK_SECRET,
    webhook_enabled: bool = True,
    credential: str = UNIT_PAT,
) -> ServerGitHubConnectionModel:
    conn = ServerGitHubConnectionModel(
        id=f"conn-{server_id}",
        server_id=server_id,
        remote_url=REMOTE_URL,
        auth_method="pat",
        wrapped_credential_dek=b"",
        kek_version=1,
        credential_nonce=b"",
        credential_ciphertext=b"",
        sync_status="idle",
        webhook_enabled=False,
    )
    apply_credential_to_connection(conn, server_id=server_id, auth_method="pat", secret=credential)
    if webhook_secret is not None:
        apply_webhook_secret_to_connection(conn, server_id=server_id, webhook_secret=webhook_secret)
    conn.webhook_enabled = webhook_enabled
    async with database.session_factory() as session:
        await SQLGitHubSyncRepository(session).save_connection(conn)
        await session.commit()
    return conn


@dataclass
class _EngineHarness:
    layout: HostStateLayout
    server_root: Path
    repo_git: Path
    repo_config: Path
    main_worktree: Path
    remote_bare: Path
    remote: _RemoteRepo
    service: GitHubSyncService
    event_bus: EventBus
    recorder: _EventRecorder
    smart: _SmartHTTPServer
    token: str = ENGINE_TOKEN
    runner_overrides: list[list[str]] = field(default_factory=list)


@pytest_asyncio.fixture
async def sync_engine_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_EngineHarness]:
    _setup_kek(monkeypatch)
    settings = AppSettings(
        host_state_dir=str(tmp_path / "host-state"),
        servers_data_dir=str(tmp_path / "servers"),
    )
    layout = ensure_host_state_layout(settings)
    server_root = tmp_path / "server"
    server_root.mkdir()

    remote_root, remote_bare = _init_bare_remote(tmp_path)
    smart = _SmartHTTPServer(remote_root)
    smart.__enter__()

    GitRepositoryService(layout).initialize(ENGINE_SERVER_ID, server_root, _empty_lockfile())
    repo_git = layout.repo_dir(ENGINE_SERVER_ID) / "repo.git"
    repo_config = layout.repo_dir(ENGINE_SERVER_ID) / "gitconfig"
    main_worktree = server_root / ".onx" / "worktrees" / "main"
    initial_main = _ref_sha(repo_git, "refs/heads/main")
    assert initial_main is not None

    await seed_server(
        ENGINE_SERVER_ID,
        "gh",
        server_root,
        server_type="vanilla",
        minecraft_version="1.20.4",
        mode="advanced",
    )
    async with database.session_factory() as session:
        session.add(
            ServerBranchModel(
                id="branch-main",
                server_id=ENGINE_SERVER_ID,
                name="main",
                head_commit_id=initial_main,
                status="active",
            )
        )
        await session.commit()

    event_bus = EventBus()
    recorder = _EventRecorder()
    for event_name in (
        "GitHubConnectedEvent",
        "GitHubDisconnectedEvent",
        "GitHubCredentialsRotatedEvent",
        "GitHubSyncedEvent",
        "GitHubPushedEvent",
        "push",
        "ping",
    ):
        event_bus.subscribe(event_name, recorder)

    runner_overrides: list[list[str]] = []

    def runner_factory(path: Path, config_path: Path) -> GitRunner:
        runner = _LoopbackGitRunner(
            repo_path=path,
            config_path=config_path,
            git_executable="git",
            timeout=60.0,
            rewrite_port=smart.port,
        )
        runner_overrides.append(runner._override_args())
        return runner

    service = GitHubSyncService(
        layout,
        session_factory=database.session_factory,
        event_bus=event_bus,
        operation_service=OperationService(event_bus=event_bus),
        git_runner_factory=runner_factory,
        git_timeout=60.0,
    )
    try:
        yield _EngineHarness(
            layout=layout,
            server_root=server_root,
            repo_git=repo_git,
            repo_config=repo_config,
            main_worktree=main_worktree,
            remote_bare=remote_bare,
            remote=_RemoteRepo(remote_bare, tmp_path / "remote-work"),
            service=service,
            event_bus=event_bus,
            recorder=recorder,
            smart=smart,
            runner_overrides=runner_overrides,
        )
    finally:
        with suppress(Exception):
            service._get_repo_write_lock().close()
        smart.__exit__()


async def _engine_connect(h: _EngineHarness, *, webhook_secret: str | None = None) -> None:
    h.smart.state.valid_tokens.add(h.token)
    status = await h.service.connect(
        ENGINE_SERVER_ID,
        remote_url=REMOTE_URL,
        auth_method="pat",
        credential_secret=h.token,
        webhook_secret=webhook_secret,
        server_root=h.server_root,
    )
    assert status.connected is True
    assert status.sync_status == "idle"


def _engine_local_main_sha(h: _EngineHarness) -> str:
    sha = _ref_sha(h.repo_git, "refs/heads/main")
    assert sha is not None
    return sha


def _assert_engine_config_has_no_secrets(h: _EngineHarness, *secrets: str) -> None:
    contents = [
        (h.repo_git / "config").read_text(encoding="utf-8"),
        h.repo_config.read_text(encoding="utf-8"),
    ]
    for content in contents:
        assert "://" not in content or "@" not in content.split("://", 1)[1].split("/", 1)[0]
        for secret in secrets:
            assert secret not in content


async def _wait_for_operation(operation_id: str, timeout: float = 20.0) -> OperationModel:
    deadline = time.monotonic() + timeout
    row: OperationModel | None = None
    while time.monotonic() < deadline:
        async with database.session_factory() as session:
            row = await session.get(OperationModel, operation_id)
        if row is not None and row.status in ("COMPLETED", "FAILED"):
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"operation {operation_id} did not finish: {row!r}")


async def _delivery_row(server_id: str, delivery_id: str) -> GitHubWebhookDeliveryModel | None:
    async with database.session_factory() as session:
        return (
            await session.execute(
                select(GitHubWebhookDeliveryModel).where(
                    GitHubWebhookDeliveryModel.server_id == server_id,
                    GitHubWebhookDeliveryModel.delivery_id == delivery_id,
                )
            )
        ).scalar_one_or_none()


async def _wait_for_delivery(
    server_id: str, delivery_id: str, expected: str, timeout: float = 20.0
) -> GitHubWebhookDeliveryModel:
    deadline = time.monotonic() + timeout
    row: GitHubWebhookDeliveryModel | None = None
    while time.monotonic() < deadline:
        row = await _delivery_row(server_id, delivery_id)
        if row is not None and row.status == expected:
            return row
        await asyncio.sleep(0.02)
    raise AssertionError(f"delivery {delivery_id} did not reach {expected}: {row!r}")


@pytest_asyncio.fixture
async def github_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from app.api.v1.routers import versioning as versioning_router

    monkeypatch.setenv("ONX_HOST_STATE_DIR", str(tmp_path / "host-state"))
    monkeypatch.setenv("ONX_SERVERS_DATA_DIR", str(tmp_path / "servers"))
    _setup_kek(monkeypatch, kek_hex="11" * 32)
    (tmp_path / "servers").mkdir(parents=True, exist_ok=True)

    gate = _FetchGate()
    reset_operation_service()
    await seed_system_state(initialized=True, access_mode="LOCAL")

    layout = ensure_host_state_layout()
    root = tmp_path / "servers" / API_SERVER_ID
    _write_server_tree(root)
    GitRepositoryService(layout).initialize(API_SERVER_ID, root, _empty_lockfile())
    LockfileService(layout).write(API_SERVER_ID, _empty_lockfile())
    repo_git = layout.repo_dir(API_SERVER_ID) / "repo.git"
    main_sha = _ref_sha(repo_git, "refs/heads/main")
    assert main_sha is not None

    await seed_server(
        API_SERVER_ID,
        API_SERVER_ID,
        root,
        port=29965,
        mode="advanced",
        server_type="paper",
        minecraft_version="1.20.4",
        status="STOPPED",
    )
    async with database.session_factory() as session:
        session.add(
            ServerBranchModel(
                id="branch-main",
                server_id=API_SERVER_ID,
                name="main",
                head_commit_id=main_sha,
                status="active",
            )
        )
        await session.commit()

    remote_root, remote_bare = _init_bare_remote(tmp_path)
    smart = _SmartHTTPServer(remote_root)
    smart.__enter__()

    app, _cb, _qb, event_bus = build_test_app()

    def runner_factory(path: Path, config_path: Path) -> _GatedLoopbackRunner:
        return _GatedLoopbackRunner(
            repo_path=path,
            config_path=config_path,
            git_executable="git",
            timeout=60.0,
            rewrite_port=smart.port,
            gate=gate,
        )

    service = versioning_router.create_github_sync_service(
        event_bus, git_runner_factory=runner_factory
    )
    app.dependency_overrides[versioning_router.get_github_sync_service] = lambda: service
    header = await seed_admin_header("u-gh-admin")

    try:
        async with open_test_client(app) as client:
            yield SimpleNamespace(
                client=client,
                header=header,
                root=root,
                layout=layout,
                repo_git=repo_git,
                main_worktree=root / ".onx" / "worktrees" / "main",
                remote_bare=remote_bare,
                remote=_RemoteRepo(remote_bare, tmp_path / "remote-work"),
                smart=smart,
                gate=gate,
                service=service,
            )
    finally:
        gate.enabled = False
        gate.release.set()
        executor = get_operation_service(event_bus).executor
        tasks = list(executor._running_tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for watcher in list(executor._timeout_watchers.values()):
            if not watcher.done():
                watcher.cancel()
        executor._running_tasks.clear()
        executor._timeout_watchers.clear()
        with suppress(Exception):
            service._get_repo_write_lock().close()
        app.dependency_overrides.pop(versioning_router.get_github_sync_service, None)
        reset_operation_service()
        smart.__exit__()


def _api_connect_body(
    *,
    token: str = API_TOKEN,
    enable_webhook: bool = True,
    webhook_secret: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "remote_url": REMOTE_URL,
        "auth_method": "pat",
        "credential_secret": token,
        "enable_webhook": enable_webhook,
    }
    if webhook_secret is not None:
        body["webhook_secret"] = webhook_secret
    return body


async def _api_connect(api: Any, **kwargs: Any) -> dict[str, Any]:
    api.smart.state.valid_tokens.add(kwargs.get("token", API_TOKEN))
    res = await api.client.post(
        f"{API_VERSIONING}/github/connect",
        json=_api_connect_body(**kwargs),
        headers=api.header,
    )
    assert res.status_code == 201, res.text
    return res.json()


async def _api_push_main(api: Any) -> dict[str, Any]:
    res = await api.client.post(
        f"{API_VERSIONING}/github/push",
        json={"branch_name": "main"},
        headers=api.header,
    )
    assert res.status_code == 200, res.text
    return res.json()


# ===========================================================================
# 1. Git Hardening, Credential Injection, Redaction & .gitattributes Scrubber
# ===========================================================================


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_git_credentials_validation() -> None:
    creds = GitCredentials(auth_method="pat", token="ghp_secret123", username="bot")
    assert creds.auth_method == "pat"
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="bad")
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="pat", token="")
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="pat", token="a\nb")
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="pat", token="tok", ssh_private_key="key")
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="pat", token="tok", username="")
    with pytest.raises(GitConfigurationError):
        GitCredentials(auth_method="ssh_deploy_key", ssh_private_key="no marker")
    with pytest.raises(GitConfigurationError):
        GitCredentials(
            auth_method="ssh_deploy_key", ssh_private_key="-----BEGIN PRIVATE KEY-----\x00"
        )
    with pytest.raises(GitConfigurationError):
        GitCredentials(
            auth_method="ssh_deploy_key",
            ssh_private_key="-----BEGIN OPENSSH PRIVATE KEY-----",
            token="t",
        )
    assert "REDACTED" in repr(creds)
    assert "secret" not in str(creds).lower() or "REDACTED" in str(creds)


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_secret_values_and_redact() -> None:
    creds = GitCredentials(auth_method="pat", token="supersecret")
    assert creds.secret_values() == ("supersecret",)
    assert redact_secrets("fatal: bad revision", ()) == "fatal: bad revision"

    text_with_secrets = (
        "token supersecret https://user:pass@github.com/x "
        "github_pat_abcdefghij123456 ghp_abcdefghij123456 "
        "-----BEGIN RSA PRIVATE KEY-----\nsecret\n-----END RSA PRIVATE KEY-----"
    )
    redacted = redact_secrets(text_with_secrets, ("supersecret",))
    for secret in (
        "supersecret",
        "user:pass",
        "github_pat_abcdefghij123456",
        "ghp_abcdefghij123456",
        "PRIVATE KEY",
        "secret\n",
    ):
        assert secret not in redacted


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_scrub_gitattributes() -> None:
    content = (
        b"# comment\n\n"
        b"*.txt text=auto filter=lfs eol=lf\n"
        b"*.jar -filter=evil diff=astextplain merge=ours textconv=cat "
        b"working-tree-encoding=UTF-16 export-subst -export-subst export-subst=true\n"
        b"* filter = cmd\n"
    )
    out = scrub_gitattributes(content)
    assert b"# comment" in out
    assert b"text=auto" in out
    for forbidden in (
        b"filter",
        b"diff",
        b"merge",
        b"textconv",
        b"working-tree-encoding",
        b"export-subst",
        b"* filter = cmd",
        b"\n*\n",
    ):
        assert forbidden not in out
    assert scrub_gitattributes(PANEL_GITATTRIBUTES_CONTENT) == PANEL_GITATTRIBUTES_CONTENT
    assert scrub_gitattributes(b"") == b""
    assert scrub_gitattributes("") == b""

    mixed = (
        b"*.upper FILTER=cmd Export-Subst text=auto\n"
        b"*.neg -FILTER=evil !Merge\n"
        b"*.bare Export-Subst\n"
        b"*.mixed Filter = lfs Diff=astextplain eol=crlf\n"
    )
    mixed_out = scrub_gitattributes(mixed)
    assert b"*.upper text=auto\n" in mixed_out
    assert b"*.mixed eol=crlf\n" in mixed_out
    for forbidden in (b"FILTER", b"Filter", b"Export-Subst", b"Diff", b"*.neg", b"*.bare"):
        assert forbidden not in mixed_out


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_pat_injection_and_error_cleanup(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path)
    token = "ghp_special -e %s $HOME spaces"
    creds = GitCredentials(auth_method="pat", token=token, username="bot-user")
    real_subprocess_run = subprocess.run

    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs["env"])
        captured["argv"] = list(argv)
        captured["env"] = env
        captured["askpass_mode"] = stat.S_IMODE(Path(env["GIT_ASKPASS"]).stat().st_mode)
        captured["token_mode"] = stat.S_IMODE(Path(env["ONX_GIT_TOKEN_FILE"]).stat().st_mode)
        captured["askpass_script"] = Path(env["GIT_ASKPASS"]).read_text(encoding="utf-8")
        askpass_env = {
            "ONX_GIT_USERNAME": env["ONX_GIT_USERNAME"],
            "ONX_GIT_TOKEN_FILE": env["ONX_GIT_TOKEN_FILE"],
        }
        u = real_subprocess_run(
            [env["GIT_ASKPASS"], "Username for 'https://github.com': "],
            capture_output=True,
            text=True,
            env=askpass_env,
        )
        p = real_subprocess_run(
            [env["GIT_ASKPASS"], "Password for 'https://github.com': "],
            capture_output=True,
            text=True,
            env=askpass_env,
        )
        captured["username_output"] = u.stdout.strip()
        captured["password_output"] = p.stdout.strip()
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        result = runner.run("status", credentials=creds)

    assert result.stdout == "ok"
    argv = captured["argv"]
    assert argv[0].endswith("git") or argv[0] == "git"
    assert "-c" in argv
    assert "credential.helper=" in argv
    assert token not in " ".join(argv)
    env = captured["env"]
    assert Path(env["GIT_ASKPASS"]).parent.parent == tmp_path / "state"
    assert captured["askpass_mode"] == 0o700
    assert captured["token_mode"] == 0o600
    assert token not in captured["askpass_script"]
    assert captured["username_output"] == env["ONX_GIT_USERNAME"]
    assert captured["password_output"] == token
    assert "SSH_AUTH_SOCK" not in env
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []

    # Transient PAT credential dir must also be wiped on timeout and command failure.
    with (
        pytest.raises(GitTimeoutError),
        patch(
            "subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=1, stderr=b"secret"),
        ),
    ):
        runner.run("status", credentials=creds)
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []

    with (
        pytest.raises(GitCommandError),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["git"], 1, stdout="", stderr="denied"),
        ),
    ):
        runner.run("status", credentials=creds, check=True)
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_ssh_injection_and_error_cleanup(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path)
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    creds = GitCredentials(auth_method="ssh_deploy_key", ssh_private_key=key)

    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = dict(kwargs["env"])
        captured["env"] = env
        ssh_parts = shlex.split(env["GIT_SSH_COMMAND"])
        key_path = Path(ssh_parts[ssh_parts.index("-i") + 1])
        captured["key_path"] = key_path
        captured["key_mode"] = stat.S_IMODE(key_path.stat().st_mode)
        captured["key_dir_mode"] = stat.S_IMODE(key_path.parent.stat().st_mode)
        captured["key_bytes"] = key_path.read_bytes()
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    with patch("subprocess.run", side_effect=fake_run):
        runner.run("fetch", credentials=creds)

    env = captured["env"]
    ssh_cmd = env["GIT_SSH_COMMAND"]
    assert f"-i {captured['key_path']}" in ssh_cmd
    for flag in (
        "IdentitiesOnly=yes",
        "BatchMode=yes",
        "PasswordAuthentication=no",
        "KbdInteractiveAuthentication=no",
        "PubkeyAuthentication=yes",
    ):
        assert flag in ssh_cmd
    assert captured["key_mode"] == 0o600
    assert captured["key_dir_mode"] == 0o700
    assert captured["key_bytes"] == (key + "\n").encode("utf-8")
    assert "SSH_AUTH_SOCK" not in env
    assert "GIT_ASKPASS" not in env
    assert "SSH_ASKPASS" not in env
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []

    # Known hosts pinning enables StrictHostKeyChecking=yes.
    kh = tmp_path / "known_hosts"
    kh.write_text("host ssh-ed25519 AAAA\n", encoding="utf-8")
    creds_kh = GitCredentials(
        auth_method="ssh_deploy_key", ssh_private_key=key, ssh_known_hosts_path=str(kh)
    )
    captured_kh: dict[str, Any] = {}

    def fake_run_kh(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_kh["env"] = dict(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    with patch("subprocess.run", side_effect=fake_run_kh):
        runner.run("fetch", credentials=creds_kh)
    assert "StrictHostKeyChecking=yes" in captured_kh["env"]["GIT_SSH_COMMAND"]
    assert str(kh) in captured_kh["env"]["GIT_SSH_COMMAND"]

    # SSH failures must wipe and remove the transient credential dir.
    with (
        pytest.raises(GitTimeoutError),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["git"], timeout=1)),
    ):
        runner.run("fetch", credentials=creds)
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []

    with (
        pytest.raises(GitCommandError),
        patch(
            "subprocess.run",
            return_value=subprocess.CompletedProcess(["git"], 1, stdout="", stderr="denied"),
        ),
    ):
        runner.run("fetch", credentials=creds)
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_git_runner_redacts_results_and_errors(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path)
    runtime_pat = "ghp_runtimeSecretToken1234567890"
    creds = GitCredentials(auth_method="pat", token=runtime_pat)
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpemPrivateKeyBody\n-----END RSA PRIVATE KEY-----"
    leaked = (
        f"token={runtime_pat} "
        "github_pat_abcdefghij123456 ghp_abcdefghij123456 "
        f"https://user:pass@github.com/o/r\n{pem}"
    )
    secrets = (
        runtime_pat,
        "github_pat_abcdefghij123456",
        "ghp_abcdefghij123456",
        "user:pass",
        "MIIEpemPrivateKeyBody",
        "BEGIN RSA PRIVATE KEY",
    )

    with patch(
        "subprocess.run",
        side_effect=lambda argv, **_kw: subprocess.CompletedProcess(
            argv, 0, stdout=leaked, stderr=leaked
        ),
    ):
        result = runner.run("status", credentials=creds)
    for field_val in (result.stdout, result.stderr, " ".join(result.argv)):
        _assert_no_secret_bytes(field_val.encode("utf-8"), secrets)

    with (
        patch(
            "subprocess.run",
            side_effect=lambda argv, **_kw: subprocess.CompletedProcess(
                argv, 1, stdout=leaked, stderr=leaked
            ),
        ),
        pytest.raises(GitCommandError) as cmd_exc,
    ):
        runner.run("status", credentials=creds)
    for field_val in (
        cmd_exc.value.message,
        cmd_exc.value.command,
        cmd_exc.value.stderr,
        repr(cmd_exc.value.details),
    ):
        _assert_no_secret_bytes(field_val.encode("utf-8"), secrets)

    def raise_timeout(argv: list[str], **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=1, stderr=leaked.encode("utf-8"))

    with (
        patch("subprocess.run", side_effect=raise_timeout),
        pytest.raises(GitTimeoutError) as timeout_exc,
    ):
        runner.run("status", credentials=creds)
    for field_val in (
        timeout_exc.value.message,
        timeout_exc.value.command,
        timeout_exc.value.stderr,
        repr(timeout_exc.value.details),
    ):
        _assert_no_secret_bytes(field_val.encode("utf-8"), secrets)


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_gitconfig_and_repo_config_contain_no_secrets(tmp_path: Path) -> None:
    runner = _make_runner(tmp_path)
    runner.run("init", "-q")
    runner.run("remote", "add", "origin", "https://github.com/o/r")

    token = "ghp_zeroSecretToken1234567890"
    runner.run("status", credentials=GitCredentials(auth_method="pat", token=token))
    repo_config_bytes = (runner.repo_path / ".git" / "config").read_bytes()
    for data in (runner.config_path.read_bytes(), repo_config_bytes):
        _assert_no_secret_config_bytes(data, (token,))

    key_body = "AAAAB3NzaC1lZDI1NTE5AAAAIZeroSecretDeployKeyBody"
    key = f"-----BEGIN OPENSSH PRIVATE KEY-----\n{key_body}\n-----END OPENSSH PRIVATE KEY-----"
    runner.run(
        "status", credentials=GitCredentials(auth_method="ssh_deploy_key", ssh_private_key=key)
    )
    for data in (
        runner.config_path.read_bytes(),
        (runner.repo_path / ".git" / "config").read_bytes(),
    ):
        _assert_no_secret_config_bytes(data, (key_body,))
    assert list((tmp_path / "state").glob(".onx-git-cred-*")) == []


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_git_save_commit_scrubs_gitattributes(tmp_path: Path) -> None:
    layout, root, worktree, _main_sha = _init_hardened_repo(tmp_path)
    _write_file(worktree, GITATTRIBUTES_RELPATH, b"* filter=pwn export-subst\n*.txt text=auto\n")
    _write_file(worktree, "plugins/sample/.gitattributes", "* filter=pwn export-subst\n")
    _write_file(worktree, "config/feature.yml", "feature: true\n")

    result = GitSaveCommitService(layout).save(
        HARDEN_SERVER_ID, root, "dev", "Harden git attributes"
    )

    assert not (worktree / "plugins/sample/.gitattributes").exists()
    assert any("plugins/sample/.gitattributes" in warning for warning in result.warnings)
    committed = _git(
        ["-C", str(worktree), "ls-tree", "-r", "--name-only", "HEAD"], isolated_env=True
    ).stdout.splitlines()
    assert GITATTRIBUTES_RELPATH in committed
    assert "plugins/sample/.gitattributes" not in committed
    assert "config/feature.yml" in committed

    root_content = _git(
        ["-C", str(worktree), "show", f"HEAD:{GITATTRIBUTES_RELPATH}"], isolated_env=True
    ).stdout.encode("utf-8")
    assert root_content == PANEL_GITATTRIBUTES_CONTENT
    assert b"filter" not in root_content
    assert b"export-subst" not in root_content
    assert (worktree / GITATTRIBUTES_RELPATH).read_bytes() == PANEL_GITATTRIBUTES_CONTENT


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_clean_export_archive_uses_no_worktree_attributes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, root, _worktree, main_sha = _init_hardened_repo(tmp_path)
    calls: list[tuple[str, ...]] = []
    original_run = GitRunner.run

    def spy_run(self: GitRunner, *args: str, **kwargs: Any) -> Any:
        calls.append(args)
        return original_run(self, *args, **kwargs)

    monkeypatch.setattr(GitRunner, "run", spy_run)
    request = CleanExportRequest(
        server_id=HARDEN_SERVER_ID,
        server_root=root,
        commit_sha=main_sha,
        destination=tmp_path / "export",
        lockfile=_empty_lockfile(),
    )
    CleanExportService(layout).export(request)

    archive_calls = [args for args in calls if args and args[0] == "archive"]
    assert archive_calls
    for args in archive_calls:
        assert "--no-worktree-attributes" in args
        assert "--format=tar" in args


# ===========================================================================
# 2. GitHub Secret Vault & Fenced RepoWriteLock
# ===========================================================================


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_vault_roundtrip_env_and_kek_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_kek(monkeypatch)
    pat = "ghp_secrettoken1234567890"
    env1 = encrypt_github_secret("srv-1", PURPOSE_PAT, pat)
    env2 = encrypt_github_secret("srv-1", PURPOSE_PAT, pat)
    assert env1.wrapped_dek != env2.wrapped_dek
    assert env1.nonce != env2.nonce
    assert env1.ciphertext != env2.ciphertext
    assert decrypt_github_secret("srv-1", PURPOSE_PAT, env1) == pat

    ssh = "-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----"
    assert (
        decrypt_github_secret(
            "srv-1",
            PURPOSE_SSH_DEPLOY_KEY,
            encrypt_github_secret("srv-1", PURPOSE_SSH_DEPLOY_KEY, ssh),
        )
        == ssh
    )
    webhook = "a" * 64
    assert (
        decrypt_github_secret(
            "srv-1",
            PURPOSE_WEBHOOK_SECRET,
            encrypt_github_secret("srv-1", PURPOSE_WEBHOOK_SECRET, webhook),
        )
        == webhook
    )

    # KEK loaded from a 0o600 file when ONX_MASTER_KEK is unset.
    monkeypatch.delenv("ONX_MASTER_KEK", raising=False)
    kek_file = tmp_path / "master.kek"
    kek_file.write_text(KEK_HEX + "\n", encoding="utf-8")
    kek_file.chmod(0o600)
    monkeypatch.setenv("ONX_MASTER_KEK_FILE", str(kek_file))
    assert stat.S_IMODE(kek_file.stat().st_mode) == 0o600

    for purpose, plaintext in (
        (PURPOSE_PAT, "ghp_kekfiletoken1234567890"),
        (
            PURPOSE_SSH_DEPLOY_KEY,
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "AAAAB3NzaC1lZDI1NTE5AAAAIKekFileSecretBody\n"
            "-----END OPENSSH PRIVATE KEY-----",
        ),
        (PURPOSE_WEBHOOK_SECRET, "b" * 64),
    ):
        env_file = encrypt_github_secret("srv-1", purpose, plaintext)
        assert decrypt_github_secret("srv-1", purpose, env_file) == plaintext


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_vault_antitransplant_and_tamper_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_kek(monkeypatch)
    pat = "ghp_secrettoken1234567890"
    env = encrypt_github_secret("srv-1", PURPOSE_PAT, pat)
    material = (pat, env.ciphertext.hex(), env.nonce.hex(), env.wrapped_dek.hex())

    with pytest.raises(ValidationError) as wrong_server:
        decrypt_github_secret("srv-2", PURPOSE_PAT, env)
    with pytest.raises(ValidationError) as wrong_purpose:
        decrypt_github_secret("srv-1", PURPOSE_WEBHOOK_SECRET, env)
    for exc_info in (wrong_server, wrong_purpose):
        _assert_no_secret_error(exc_info.value, *material)
        assert set(exc_info.value.details) == {"field", "purpose"}
        assert exc_info.value.details["field"] == "credential"

    bad_kek = EncryptedSecretEnvelope(
        wrapped_dek=env.wrapped_dek,
        kek_version=env.kek_version + 1,
        nonce=env.nonce,
        ciphertext=env.ciphertext,
    )
    with pytest.raises(MasterKekVersionMismatchError) as wrong_kek:
        decrypt_github_secret("srv-1", PURPOSE_PAT, bad_kek)
    _assert_no_secret_error(wrong_kek.value, *material)
    assert wrong_kek.value.details == {
        "active_kek_version": env.kek_version,
        "stored_kek_version": env.kek_version + 1,
    }

    tampered_envelopes = (
        EncryptedSecretEnvelope(
            wrapped_dek=env.wrapped_dek,
            kek_version=env.kek_version,
            nonce=env.nonce,
            ciphertext=env.ciphertext[:-1] + bytes([env.ciphertext[-1] ^ 1]),
        ),
        EncryptedSecretEnvelope(
            wrapped_dek=env.wrapped_dek,
            kek_version=env.kek_version,
            nonce=bytes([env.nonce[0] ^ 1]) + env.nonce[1:],
            ciphertext=env.ciphertext,
        ),
        EncryptedSecretEnvelope(
            wrapped_dek=env.wrapped_dek[:-1] + bytes([env.wrapped_dek[-1] ^ 1]),
            kek_version=env.kek_version,
            nonce=env.nonce,
            ciphertext=env.ciphertext,
        ),
    )
    for envelope in tampered_envelopes:
        with pytest.raises(ValidationError) as tamper_exc:
            decrypt_github_secret("srv-1", PURPOSE_PAT, envelope)
        _assert_no_secret_error(tamper_exc.value, *material)
        assert tamper_exc.value.details == {"field": "credential", "purpose": PURPOSE_PAT}


@pytest.mark.no_isolated_db
@_POSIX_ONLY
def test_vault_validation_keypair_hints_and_webhook_hmac() -> None:
    with pytest.raises(ValidationError):
        encrypt_github_secret("srv-1", "bad-purpose", "x")
    with pytest.raises(ValidationError):
        encrypt_github_secret("srv-1", PURPOSE_PAT, "")
    with pytest.raises(ValidationError):
        encrypt_github_secret("srv-1", PURPOSE_PAT, "a\nb")
    with pytest.raises(ValidationError):
        encrypt_github_secret("srv-1", PURPOSE_SSH_DEPLOY_KEY, "no marker")

    kp = generate_ed25519_deploy_keypair("srv-1")
    assert "-----BEGIN OPENSSH PRIVATE KEY-----" in kp.private_key_pem
    assert kp.public_key_openssh.startswith("ssh-ed25519 ")
    assert kp.fingerprint_sha256.startswith("SHA256:")
    assert kp.fingerprint_sha256 == compute_ssh_public_key_fingerprint(kp.public_key_openssh)
    assert "REDACTED" in repr(kp)
    assert kp.private_key_pem not in repr(kp)

    token = "github_pat_abcdefghij123456"
    hint = make_credential_hint("pat", token=token)
    assert token not in hint
    assert hint.endswith(token[-4:])
    assert make_credential_hint("ssh_deploy_key", public_key=kp.public_key_openssh).startswith(
        "SHA256:"
    )

    body = b'{"hello":1}'
    secret = "s" * 32
    expected_digest = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    sig = f"sha256={expected_digest}"
    assert verify_github_webhook_signature(secret, body, sig) is True
    assert_valid_webhook_signature(secret, body, sig)

    wrong_secret = "t" * 32
    wrong_secret_digest = hmac.new(wrong_secret.encode(), body, hashlib.sha256).hexdigest()
    negative_cases: list[tuple[str, bytes, str | None]] = [
        (secret, body, "sha256=" + "0" * 64),
        (secret, b"x", sig),
        (wrong_secret, body, sig),
        (secret, body, None),
        (secret, body, ""),
        (secret, body, "sha1=" + expected_digest),
        (secret, body, "SHA256=" + expected_digest),
        (secret, body, expected_digest),
        (secret, body, "sha256=" + expected_digest[:-1]),
        (secret, body, "sha256=" + expected_digest + "00"),
        (secret, body, "sha256=" + "z" * 64),
    ]
    for case_secret, case_body, case_header in negative_cases:
        with pytest.raises(WebhookSignatureError) as exc_info:
            assert_valid_webhook_signature(case_secret, case_body, case_header)
        assert verify_github_webhook_signature(case_secret, case_body, case_header) is False
        err = exc_info.value
        assert err.code == "GITHUB_WEBHOOK_SIGNATURE_INVALID"
        assert err.http_status == 401
        assert err.details == {}
        _assert_no_secret_error(
            err,
            secret,
            wrong_secret,
            expected_digest,
            wrong_secret_digest,
            "0" * 64,
            "sha256=",
        )
        if case_header:
            _assert_no_secret_error(err, case_header)
    assert verify_github_webhook_signature(secret, "notbytes", sig) is False  # type: ignore[arg-type]

    assert len(generate_webhook_secret(32)) == 64
    with pytest.raises(ValidationError):
        generate_webhook_secret(16)


@_POSIX_ONLY
async def test_vault_orm_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_kek(monkeypatch)
    await seed_server("srv-1", "srv-1", tmp_path / "srv-1", minecraft_version="1.21")
    await seed_server("srv-2", "srv-2", tmp_path / "srv-2", minecraft_version="1.21")

    async with database.session_factory() as session:
        conn = ServerGitHubConnectionModel(
            id="conn-1",
            server_id="srv-1",
            remote_url="https://github.com/o/r",
            auth_method="pat",
            wrapped_credential_dek=b"\x00" * 60,
            kek_version=1,
            credential_nonce=b"\x00" * 12,
            credential_ciphertext=b"\x00" * 16,
        )
        apply_credential_to_connection(
            conn, server_id="srv-1", auth_method="pat", secret="ghp_abc1234567890"
        )
        session.add(conn)
        await session.commit()

        creds = decrypt_connection_credential(conn)
        assert creds.auth_method == "pat"
        assert creds.token == "ghp_abc1234567890"
        assert "ghp_abc" not in repr(creds)

        apply_webhook_secret_to_connection(conn, server_id="srv-1", webhook_secret="w" * 64)
        await session.commit()
        assert decrypt_connection_webhook_secret(conn) == "w" * 64

        clear_webhook_secret_on_connection(conn)
        await session.commit()
        assert decrypt_connection_webhook_secret(conn) is None

        keypair = generate_ed25519_deploy_keypair("srv-2")
        ssh_conn = ServerGitHubConnectionModel(
            id="conn-ssh",
            server_id="srv-2",
            remote_url="ssh://git@github.com/o/r",
            auth_method="ssh_deploy_key",
            wrapped_credential_dek=b"\x00" * 60,
            kek_version=1,
            credential_nonce=b"\x00" * 12,
            credential_ciphertext=b"\x00" * 16,
        )
        apply_credential_to_connection(
            ssh_conn,
            server_id="srv-2",
            auth_method="ssh_deploy_key",
            secret=keypair.private_key_pem,
            deploy_public_key=keypair.public_key_openssh,
        )
        session.add(ssh_conn)
        await session.commit()

        ssh_creds = decrypt_connection_credential(ssh_conn)
        assert ssh_creds.auth_method == "ssh_deploy_key"
        assert ssh_creds.ssh_private_key == keypair.private_key_pem
        assert ssh_conn.deploy_public_key == keypair.public_key_openssh
        assert ssh_conn.credential_hint == keypair.fingerprint_sha256
        assert "PRIVATE KEY" not in repr(ssh_creds)


async def test_repo_write_lock_async() -> None:
    lock = RepoWriteLock(
        session_factory=database.session_factory,
        ttl_seconds=1.0,
        heartbeat_interval_seconds=0.1,
        wait_timeout_seconds=1.0,
    )
    try:
        with pytest.raises(ValidationError):
            async with lock.acquire("srv-1", operation="nope"):
                pass

        tokens: list[int] = []
        async with lock.acquire("srv-1", operation="fetch", holder_id="h1") as lease:
            assert lease.operation == "fetch"
            assert lease.server_id == "srv-1"
            tokens.append(lease.fencing_token)
            await lease.assert_valid()

        async with lock.acquire("srv-1", operation="push", holder_id="h2") as lease2:
            tokens.append(lease2.fencing_token)
        assert tokens[1] == tokens[0] + 1

        # Contested fail_fast and wait_timeout expiry
        async with lock.acquire("srv-1", operation="gc", holder_id="holder") as held:
            with pytest.raises(RepoLeaseTimeoutError):
                async with lock.acquire("srv-1", operation="fetch", fail_fast=True):
                    pass
            started = time.monotonic()
            with pytest.raises(RepoLeaseTimeoutError) as async_timeout:
                async with lock.acquire("srv-1", operation="push", wait_timeout=0.06):
                    pass
            elapsed = time.monotonic() - started
            await held.assert_valid()
        assert async_timeout.value.http_status == 409
        assert isinstance(async_timeout.value, ConflictError)
        assert elapsed >= 0.04

        # Stale token detection fails closed across sync & async verifiers
        async with lock.acquire("srv-1", operation="fetch", holder_id="a") as lease_a:
            token_a = lease_a.fencing_token
        async with lock.acquire("srv-1", operation="fetch", holder_id="b"):
            pass
        with pytest.raises(FencingTokenMismatchError):
            await lock.assert_fencing_token("srv-1", token_a)
        with pytest.raises(FencingTokenMismatchError):
            lock.assert_fencing_token_sync("srv-1", token_a)
        with pytest.raises(FencingTokenMismatchError):
            await lease_a.assert_valid()
        with pytest.raises(FencingTokenMismatchError):
            lease_a.assert_valid_sync()
    finally:
        lock.close()


def test_repo_write_lock_sync_and_heartbeat() -> None:
    lock = RepoWriteLock(
        session_factory=database.session_factory,
        ttl_seconds=1.0,
        heartbeat_interval_seconds=0.05,
        wait_timeout_seconds=1.0,
    )

    def _expires_at() -> datetime:
        sync_factory = lock._manager._get_sync_factory()
        with sync_factory() as session:
            value = session.execute(
                text("SELECT expires_at FROM server_repo_leases WHERE server_id = :sid"),
                {"sid": "srv-1"},
            ).scalar_one()
        return datetime.fromisoformat(str(value))

    try:
        sync_tokens: list[int] = []
        for operation in ("fetch", "push", "gc"):
            with lock.acquire_sync("srv-1", operation=operation) as lease:
                assert lease.operation == operation
                sync_tokens.append(lease.fencing_token)
                lease.assert_valid_sync()
                lease.fencing_verifier()()
        assert sync_tokens[0] >= 1
        assert sync_tokens[1] == sync_tokens[0] + 1
        assert sync_tokens[2] == sync_tokens[1] + 1

        # Contested fail_fast and wait_timeout expiry
        with lock.acquire_sync("srv-1", operation="fetch", holder_id="h"):
            with (
                pytest.raises(RepoLeaseTimeoutError),
                lock.acquire_sync("srv-1", operation="push", fail_fast=True),
            ):
                pass
            started = time.monotonic()
            with (
                pytest.raises(RepoLeaseTimeoutError) as timeout_exc,
                lock.acquire_sync("srv-1", operation="push", wait_timeout=0.06),
            ):
                pass
            elapsed = time.monotonic() - started
        assert timeout_exc.value.code == "REPO_LEASE_TIMEOUT"
        assert timeout_exc.value.http_status == 409
        assert isinstance(timeout_exc.value, ConflictError)
        assert elapsed >= 0.04

        # Heartbeat thread must advance the DB expires_at timestamp.
        waiter = threading.Event()
        with lock.acquire_sync("srv-1", operation="gc", ttl_seconds=1.0) as lease:
            first_expiry = _expires_at()
            second_expiry = first_expiry
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                waiter.wait(0.02)
                second_expiry = _expires_at()
                if second_expiry > first_expiry:
                    break
            lease.assert_valid_sync()
        assert second_expiry > first_expiry
    finally:
        lock.close()


# ===========================================================================
# 3. GitHub Sync Service Unit Tests
# ===========================================================================


async def test_simple_mode_guard_rejects_every_public_operation(
    sync_unit_harness: _UnitHarness,
) -> None:
    service = sync_unit_harness.service
    calls = [
        lambda: service.generate_deploy_key(UNIT_SIMPLE_SERVER),
        lambda: service.connect(
            UNIT_SIMPLE_SERVER,
            remote_url=REMOTE_URL,
            auth_method="pat",
            credential_secret=UNIT_PAT,
        ),
        lambda: service.rotate_credentials(UNIT_SIMPLE_SERVER, credential_secret=UNIT_PAT),
        lambda: service.disconnect(UNIT_SIMPLE_SERVER),
        lambda: service.fetch_first_sync(UNIT_SIMPLE_SERVER),
        lambda: service.push_branch(UNIT_SIMPLE_SERVER, "main"),
        lambda: service.get_status(UNIT_SIMPLE_SERVER),
        lambda: service.list_deliveries(UNIT_SIMPLE_SERVER),
        lambda: service.redeliver_webhook(UNIT_SIMPLE_SERVER, "delivery-1"),
    ]
    for call in calls:
        with pytest.raises(ServerModeVersioningDisabledError) as exc_info:
            await call()
        assert exc_info.value.http_status == 409
        assert exc_info.value.code == "SERVER_MODE_VERSIONING_DISABLED"


@_POSIX_ONLY
async def test_invalid_server_segment_is_rejected(sync_unit_harness: _UnitHarness) -> None:
    with pytest.raises(InvalidValueError):
        await sync_unit_harness.service.get_status("../escape")


@pytest.mark.no_isolated_db
@pytest.mark.parametrize(
    "url",
    [
        "ext::sh -c id",
        "fd::3",
        "file::/tmp/repo.git",
        "https://tok@github.com/octo/mc-server.git",
        "https://gitlab.com/octo/mc-server.git",
        "https://github.com/octo/mc-server.git\n",
        " https://github.com/octo/mc-server.git",
        "ssh://git@github.com:22/octo/mc-server.git",
        "https://github.com/octo/mc-server.git/extra",
        "git@github.com:octo/mc-server.git",
    ],
)
def test_remote_url_validation_rejects_hostile_forms(url: str) -> None:
    with pytest.raises(GitRemoteUrlError):
        GitHubSyncService._validate_remote_and_auth(url, "pat")


@pytest.mark.no_isolated_db
def test_remote_url_and_auth_method_must_agree() -> None:
    https = "https://github.com/octo/mc-server.git"
    ssh = "ssh://git@github.com/octo/mc-server.git"
    assert GitHubSyncService._validate_remote_and_auth(https, "pat") == https
    assert GitHubSyncService._validate_remote_and_auth(ssh, "ssh_deploy_key") == ssh
    with pytest.raises(ValidationError) as pat_mismatch:
        GitHubSyncService._validate_remote_and_auth(ssh, "pat")
    assert pat_mismatch.value.details["field"] == "remote_url"
    with pytest.raises(ValidationError) as ssh_mismatch:
        GitHubSyncService._validate_remote_and_auth(https, "ssh_deploy_key")
    assert ssh_mismatch.value.details["field"] == "remote_url"
    with pytest.raises(ValidationError):
        GitHubSyncService._validate_remote_and_auth(https, "oauth")
    with pytest.raises(ValidationError):
        GitHubSyncService._validate_remote_and_auth(https, "")  # type: ignore[arg-type]


@_POSIX_ONLY
async def test_generate_deploy_key_redacts_private_material(
    sync_unit_harness: _UnitHarness,
) -> None:
    result = await sync_unit_harness.service.generate_deploy_key(
        UNIT_ADVANCED_SERVER, comment="unit-test"
    )
    assert isinstance(result, GeneratedDeployKeyResult)
    assert result.public_key_openssh.startswith("ssh-ed25519 ")
    assert result.fingerprint_sha256.startswith("SHA256:")
    assert result.public_key_openssh.endswith("unit-test")
    assert "-----BEGIN OPENSSH PRIVATE KEY-----" in result.private_key_pem
    for rendered in (repr(result), str(result)):
        assert "***REDACTED***" in rendered
        assert result.private_key_pem not in rendered
        assert "BEGIN OPENSSH PRIVATE KEY" not in rendered


@pytest.mark.no_isolated_db
@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: Authentication failed for 'https://github.com/octo/mc-server.git/'",
        "remote: Invalid username or token.",
        "fatal: could not read Username for 'https://github.com': terminal prompts disabled",
        "The requested URL returned error: 401",
        "The requested URL returned error: 403",
        "remote: Repository not found.",
        "git@github.com: Permission denied (publickey).",
        "remote: Write access to repository not granted.",
        "remote: Deploy key does not have write access.",
        "remote: Permission to octo/mc-server.git denied to deploy-key.",
        "remote: Bad credentials",
    ],
)
def test_classifier_maps_auth_failures_to_reauthentication(stderr: str) -> None:
    classified = classify_git_remote_error(_command_error(stderr), auth_method="pat", branch="main")
    assert isinstance(classified, GitHubAuthFailedError)
    assert classified.needs_reauth is True
    assert classified.http_status == 409
    assert classified.code == "GITHUB_AUTH_FAILED"


@pytest.mark.no_isolated_db
def test_classifier_never_leaks_extra_secrets() -> None:
    secret = "ghp_supersecretvalue9876543210"
    classified = classify_git_remote_error(
        _command_error(f"remote: Invalid username or token {secret} for 'https://x@github.com'"),
        auth_method="pat",
        extra_secrets=(secret,),
    )
    assert isinstance(classified, GitHubAuthFailedError)
    _assert_no_secret_error(classified, secret)
    assert classified.details["needs_reauth"] is True


@pytest.mark.no_isolated_db
@pytest.mark.parametrize(
    "stderr",
    [
        "! [rejected]        main -> main (non-fast-forward)",
        "! [rejected]        main -> main (fetch first)",
        "! [rejected]        main -> main (cannot lock ref 'refs/heads/main')",
        "Updates were rejected because the tip of your current branch is behind",
        "Updates were rejected because the remote contains work that you do not have",
    ],
)
def test_classifier_rejects_non_fast_forward_main(stderr: str) -> None:
    classified = classify_git_remote_error(
        _command_error(stderr),
        auth_method="pat",
        branch="main",
        local_sha="a" * 40,
        remote_sha="b" * 40,
    )
    assert isinstance(classified, NonFastForwardMainError)
    assert classified.http_status == 409
    assert classified.code == "GITHUB_NON_FAST_FORWARD_MAIN"
    assert classified.details["local_sha"] == "a" * 40
    assert classified.details["remote_sha"] == "b" * 40


@pytest.mark.no_isolated_db
@pytest.mark.parametrize(
    "stderr",
    [
        "! [rejected]        feat -> feat (non-fast-forward)",
        "! [rejected]        feat -> feat (fetch first)",
        "remote: error: GH001: Large files detected.",
        "remote: error: Protected branch update failed",
        "remote rejected: pre-receive hook declined",
    ],
)
def test_classifier_rejects_feature_branch_pushes(stderr: str) -> None:
    classified = classify_git_remote_error(
        _command_error(stderr), auth_method="pat", branch="feat/spawn"
    )
    assert isinstance(classified, GitHubPushRejectedError)
    assert classified.http_status == 409
    assert classified.code == "GITHUB_PUSH_REJECTED"


@pytest.mark.no_isolated_db
def test_classifier_preserves_timeouts_and_transient_network_errors() -> None:
    timeout = GitTimeoutError("timed out", command="fetch", timeout_seconds=1.0)
    assert classify_git_remote_error(timeout, auth_method="pat") is timeout

    transient = _command_error("fatal: unable to access: Could not resolve host")
    result = classify_git_remote_error(transient, auth_method="pat")
    assert result is transient
    assert not isinstance(result, GitHubAuthFailedError)


@_POSIX_ONLY
async def test_force_push_is_denied_before_touching_git(
    sync_unit_harness: _UnitHarness,
) -> None:
    with pytest.raises(NonFastForwardMainError) as main_exc:
        await sync_unit_harness.service.push_branch(UNIT_ADVANCED_SERVER, "main", force=True)
    assert main_exc.value.code == "GITHUB_NON_FAST_FORWARD_MAIN"

    with pytest.raises(GitHubPushRejectedError) as feature_exc:
        await sync_unit_harness.service.push_branch(UNIT_ADVANCED_SERVER, "feat/spawn", force=True)
    assert feature_exc.value.code == "GITHUB_PUSH_REJECTED"
    assert feature_exc.value.details["reason"] == "force_push_forbidden"


@_POSIX_ONLY
async def test_webhook_fails_closed_without_leaking_secrets(
    sync_unit_harness: _UnitHarness,
) -> None:
    service = sync_unit_harness.service
    body = _push_payload()

    # Missing connection and Simple-mode server fail identically with 401.
    for target, delivery_id in (
        (UNIT_ADVANCED_SERVER, "d-missing"),
        (UNIT_SIMPLE_SERVER, "d-simple"),
    ):
        with pytest.raises(WebhookSignatureError) as exc:
            await service.ingest_webhook(
                target,
                raw_body=body,
                signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
                delivery_id=delivery_id,
                event_type="push",
            )
        assert exc.value.http_status == 401

    # Connected but webhook disabled.
    disabled = await _seed_unit_connection(webhook_enabled=False)
    assert disabled.webhook_enabled is False
    with pytest.raises(WebhookSignatureError):
        await service.ingest_webhook(
            UNIT_ADVANCED_SERVER,
            raw_body=body,
            signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
            delivery_id="d-disabled",
            event_type="push",
        )

    # Re-enable webhook and exercise signature failures.
    async with database.session_factory() as session:
        row = await SQLGitHubSyncRepository(session).get_connection(UNIT_ADVANCED_SERVER)
        assert row is not None
        row.webhook_enabled = True
        await session.commit()

    for bad_sig in (
        None,
        "",
        "sha256=" + "0" * 64,
        "sha1=" + "0" * 40,
        _signature(UNIT_WEBHOOK_SECRET, body[::-1]),
    ):
        with pytest.raises(WebhookSignatureError) as exc_info:
            await service.ingest_webhook(
                UNIT_ADVANCED_SERVER,
                raw_body=body,
                signature_header=bad_sig,
                delivery_id="d-bad-signature",
                event_type="push",
            )
        _assert_no_secret_error(
            exc_info.value, UNIT_WEBHOOK_SECRET, hashlib.sha256(body).hexdigest()
        )


@_POSIX_ONLY
async def test_valid_push_webhook_enqueues_only_and_dedupes(
    sync_unit_harness: _UnitHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _seed_unit_connection()
    service = sync_unit_harness.service

    async def _must_not_sync(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("ingest_webhook must never execute git fetch")

    monkeypatch.setattr(service, "fetch_first_sync", _must_not_sync)

    body = _push_payload()
    result = await service.ingest_webhook(
        UNIT_ADVANCED_SERVER,
        raw_body=body,
        signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
        delivery_id="delivery-1",
        event_type="push",
    )
    assert result.status == "queued"
    assert result.deduplicated is False
    assert result.operation_id is not None
    assert sync_unit_harness.dispatcher_calls == [
        (UNIT_ADVANCED_SERVER, result.operation_id, "delivery-1")
    ]

    async with database.session_factory() as session:
        operations = (await session.execute(select(OperationModel))).scalars().all()
        deliveries = (
            (
                await session.execute(
                    select(GitHubWebhookDeliveryModel).where(
                        GitHubWebhookDeliveryModel.server_id == UNIT_ADVANCED_SERVER
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(operations) == 1
    assert operations[0].type == OperationType.GITHUB_SYNC.value
    assert operations[0].status == OperationStatus.QUEUED.value
    assert operations[0].target_type == "server"
    assert operations[0].target_id == UNIT_ADVANCED_SERVER
    assert len(deliveries) == 1
    assert deliveries[0].status == "queued"
    assert deliveries[0].operation_id == result.operation_id
    assert deliveries[0].signature_valid is True

    duplicate = await service.ingest_webhook(
        UNIT_ADVANCED_SERVER,
        raw_body=body,
        signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
        delivery_id="delivery-1",
        event_type="push",
    )
    assert duplicate.status == "deduplicated"
    assert duplicate.deduplicated is True
    assert duplicate.operation_id == result.operation_id
    assert len(sync_unit_harness.dispatcher_calls) == 1

    async with database.session_factory() as session:
        assert len((await session.execute(select(OperationModel))).scalars().all()) == 1
        assert len((await session.execute(select(GitHubWebhookDeliveryModel))).scalars().all()) == 1

    dedupe_events = [
        event
        for event in sync_unit_harness.recorder.events
        if isinstance(event, GitHubWebhookReceivedEvent) and event.deduplicated
    ]
    assert len(dedupe_events) == 1
    assert dedupe_events[0].operation_id == result.operation_id


@_POSIX_ONLY
async def test_ping_webhook_is_ignored_without_an_operation(
    sync_unit_harness: _UnitHarness,
) -> None:
    await _seed_unit_connection()
    body = json.dumps({"zen": "Keep it logically awesome."}).encode("utf-8")
    result = await sync_unit_harness.service.ingest_webhook(
        UNIT_ADVANCED_SERVER,
        raw_body=body,
        signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
        delivery_id="delivery-ping",
        event_type="ping",
    )
    assert result.status == "ignored"
    assert result.operation_id is None
    assert sync_unit_harness.dispatcher_calls == []

    async with database.session_factory() as session:
        assert (await session.execute(select(OperationModel))).scalars().all() == []
        delivery = (
            await session.execute(
                select(GitHubWebhookDeliveryModel).where(
                    GitHubWebhookDeliveryModel.delivery_id == "delivery-ping"
                )
            )
        ).scalar_one()
    assert delivery.status == "ignored"
    assert delivery.processed_at is not None


@_POSIX_ONLY
async def test_redelivery_increments_count_and_creates_fresh_operations(
    sync_unit_harness: _UnitHarness,
) -> None:
    await _seed_unit_connection()
    body = _push_payload()
    first = await sync_unit_harness.service.ingest_webhook(
        UNIT_ADVANCED_SERVER,
        raw_body=body,
        signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
        delivery_id="delivery-redeliver",
        event_type="push",
    )
    assert first.operation_id is not None

    for expected_count in (1, 2):
        result = await sync_unit_harness.service.redeliver_webhook(
            UNIT_ADVANCED_SERVER, "delivery-redeliver", actor_id="operator-1"
        )
        assert result.status == "queued"
        assert result.redelivered is True
        assert result.redelivery_count == expected_count
        assert result.operation_id is not None
        assert result.operation_id != first.operation_id

    assert len(sync_unit_harness.dispatcher_calls) == 3
    async with database.session_factory() as session:
        assert len((await session.execute(select(OperationModel))).scalars().all()) == 3
        delivery = (
            await session.execute(
                select(GitHubWebhookDeliveryModel).where(
                    GitHubWebhookDeliveryModel.delivery_id == "delivery-redeliver"
                )
            )
        ).scalar_one()
    assert delivery.redelivery_count == 2
    redelivery_events = [
        event
        for event in sync_unit_harness.recorder.events
        if isinstance(event, GitHubWebhookReceivedEvent) and event.redelivered
    ]
    assert len(redelivery_events) == 2
    assert all(event.actor_id == "operator-1" for event in redelivery_events)


@_POSIX_ONLY
async def test_list_deliveries_is_reverse_chronological_and_secret_free(
    sync_unit_harness: _UnitHarness,
) -> None:
    await _seed_unit_connection()
    now = datetime.now(UTC)
    async with database.session_factory() as session:
        repo = SQLGitHubSyncRepository(session)
        for delivery_id, received_at in (
            ("older", now - timedelta(minutes=5)),
            ("newer", now),
        ):
            await repo.create_webhook_delivery(
                GitHubWebhookDeliveryModel(
                    id=f"row-{delivery_id}",
                    server_id=UNIT_ADVANCED_SERVER,
                    delivery_id=delivery_id,
                    event_type="push",
                    ref="refs/heads/main",
                    payload_sha256=hashlib.sha256(delivery_id.encode()).hexdigest(),
                    raw_payload='{"secret": "' + UNIT_WEBHOOK_SECRET + '"}',
                    signature_valid=True,
                    status="queued",
                    redelivery_count=0,
                    received_at=received_at,
                )
            )
        await session.commit()

    records = await sync_unit_harness.service.list_deliveries(UNIT_ADVANCED_SERVER, limit=10)
    assert [record.delivery_id for record in records] == ["newer", "older"]
    for record in records:
        rendered = repr(record)
        assert UNIT_WEBHOOK_SECRET not in rendered
        assert UNIT_PAT not in rendered
        assert not hasattr(record, "raw_payload")


@_POSIX_ONLY
async def test_oversized_webhook_payload_is_rejected(sync_unit_harness: _UnitHarness) -> None:
    await _seed_unit_connection()
    body = b"{" + b" " * (2 * 1024 * 1024) + b"}"
    with pytest.raises(ValidationError) as exc_info:
        await sync_unit_harness.service.ingest_webhook(
            UNIT_ADVANCED_SERVER,
            raw_body=body,
            signature_header=_signature(UNIT_WEBHOOK_SECRET, body),
            delivery_id="delivery-huge",
            event_type="push",
        )
    assert exc_info.value.details["field"] == "raw_body"


@_POSIX_ONLY
async def test_status_and_dto_never_expose_secret_material(
    sync_unit_harness: _UnitHarness,
) -> None:
    await _seed_unit_connection()
    status = await sync_unit_harness.service.get_status(UNIT_ADVANCED_SERVER)
    assert isinstance(status, GitHubConnectionStatus)
    assert status.connected is True
    assert status.webhook_enabled is True
    assert status.auth_method == "pat"
    assert status.generated_webhook_secret is None
    assert status.credential_hint is not None
    assert status.credential_hint != UNIT_PAT

    async with database.session_factory() as session:
        row = await SQLGitHubSyncRepository(session).get_connection(UNIT_ADVANCED_SERVER)
    assert row is not None
    ciphertext = bytes(row.credential_ciphertext)
    webhook_ciphertext = bytes(row.webhook_ciphertext or b"")

    rendered = f"{status!r}\n{status!s}"
    for value in (UNIT_PAT, UNIT_WEBHOOK_SECRET, ciphertext.hex(), webhook_ciphertext.hex()):
        assert value not in rendered

    generated = GitHubConnectionStatus(
        server_id=UNIT_ADVANCED_SERVER,
        connected=True,
        generated_webhook_secret=UNIT_WEBHOOK_SECRET,
    )
    assert UNIT_WEBHOOK_SECRET not in repr(generated)
    assert UNIT_WEBHOOK_SECRET not in str(generated)
    assert "***REDACTED***" in repr(generated)

    disconnected = await sync_unit_harness.service.get_status(UNIT_OTHER_SERVER)
    assert disconnected.connected is False
    assert disconnected.sync_status == "disconnected"


# ===========================================================================
# 4. GitHub Sync Engine Integration (Real Bare Remote + Smart HTTP)
# ===========================================================================


@_POSIX_ONLY
async def test_engine_connect_empty_remote_push_main_and_credential_free_config(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    assert h.smart.state.missing_auth >= 1
    assert any(authorized for _, _, authorized in h.smart.state.request_log)

    config_text = (h.repo_git / "config").read_text(encoding="utf-8")
    assert f"url = {REMOTE_URL}" in config_text
    assert "filemode = true" in config_text
    _assert_engine_config_has_no_secrets(h, h.token)

    assert any(isinstance(event, GitHubConnectedEvent) for event in h.recorder.events)
    assert h.runner_overrides
    for overrides in h.runner_overrides:
        for key, value in GIT_HARDENING_OVERRIDES:
            assert f"{key}={value}" in overrides
        assert any(arg.startswith(f"url.http://127.0.0.1:{h.smart.port}/") for arg in overrides)

    synced = await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    assert synced.sync_status == "ahead"
    main_state = next(state for state in synced.branches if state.branch == "main")
    assert main_state.status == "local_only"
    assert main_state.remote_sha is None

    local_sha = _engine_local_main_sha(h)
    pushed = await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    assert pushed.sync_status == "synced"
    assert pushed.commit_sha == local_sha
    assert _ref_sha(h.remote_bare, "refs/heads/main") == local_sha
    assert any(isinstance(event, GitHubPushedEvent) for event in h.recorder.events)
    _assert_engine_config_has_no_secrets(h, h.token)


@_POSIX_ONLY
async def test_engine_fetch_first_fast_forwards_main_worktree_and_ledger(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    previous = _engine_local_main_sha(h)
    remote_sha = h.remote.advance_main("remote.txt", b"from github\n", "Remote GitHub commit")
    assert remote_sha != previous

    result = await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    assert result.main_fast_forwarded is True
    assert result.previous_main_sha == previous
    assert result.main_sha == remote_sha
    assert result.sync_status == "synced"
    assert _engine_local_main_sha(h) == remote_sha
    assert (h.main_worktree / "remote.txt").read_text(encoding="utf-8") == "from github\n"
    assert _git(["rev-parse", "HEAD"], cwd=h.main_worktree).stdout.strip() == remote_sha

    async with database.session_factory() as session:
        branch = await session.get(ServerBranchModel, "branch-main")
        commit = await session.get(ServerCommitModel, remote_sha)
        connection = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
    assert branch is not None and branch.head_commit_id == remote_sha
    assert commit is not None and commit.message == "Remote GitHub commit"
    assert connection is not None
    assert connection.sync_status == "synced"
    assert connection.last_error_code is None


@_POSIX_ONLY
async def test_engine_dirty_main_worktree_blocks_fast_forward(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    previous = _engine_local_main_sha(h)
    h.remote.advance_main("remote.txt", b"remote\n", "Advance remote main")

    tracked = h.main_worktree / "onx-jars.lock.json"
    dirty_content = tracked.read_text(encoding="utf-8") + "\n// local edit\n"
    tracked.write_text(dirty_content, encoding="utf-8")

    with pytest.raises(DirtyWorktreeError):
        await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)

    assert tracked.read_text(encoding="utf-8") == dirty_content
    assert _engine_local_main_sha(h) == previous
    async with database.session_factory() as session:
        connection = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
    assert connection is not None
    assert connection.sync_status == "behind"


@_POSIX_ONLY
async def test_engine_non_fast_forward_main_is_rejected_without_mutation(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    local_sha = _commit_worktree(h.main_worktree, "local.txt", b"local\n", "Local main commit")
    remote_sha = h.remote.advance_main("remote.txt", b"remote\n", "Remote main commit")
    assert local_sha != remote_sha

    with pytest.raises(NonFastForwardMainError) as exc_info:
        await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    assert exc_info.value.http_status == 409
    assert _engine_local_main_sha(h) == local_sha
    assert _git(["rev-parse", "HEAD"], cwd=h.main_worktree).stdout.strip() == local_sha
    assert _ref_sha(h.remote_bare, "refs/heads/main") == remote_sha

    async with database.session_factory() as session:
        connection = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
    assert connection is not None
    assert connection.sync_status == "conflict"
    assert connection.last_error_code == "GITHUB_NON_FAST_FORWARD_MAIN"
    assert connection.branch_sync_json is not None
    main_state = next(item for item in connection.branch_sync_json if item["branch"] == "main")
    assert main_state["status"] == "diverged"
    assert main_state["ahead_count"] >= 1
    assert main_state["behind_count"] >= 1

    with pytest.raises(NonFastForwardMainError):
        await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    assert _ref_sha(h.remote_bare, "refs/heads/main") == remote_sha


@_POSIX_ONLY
async def test_engine_multi_branch_sync_states_and_feature_push(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    branches = GitBranchService(h.layout)

    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "synced")
    await h.service.push_branch(ENGINE_SERVER_ID, "synced", server_root=h.server_root)

    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "ahead")
    await h.service.push_branch(ENGINE_SERVER_ID, "ahead", server_root=h.server_root)
    _commit_worktree(
        h.server_root / ".onx" / "worktrees" / "ahead",
        "ahead.txt",
        b"ahead\n",
        "Local ahead commit",
    )

    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "behind")
    await h.service.push_branch(ENGINE_SERVER_ID, "behind", server_root=h.server_root)
    h.remote.advance_branch("behind", "behind.txt", b"behind\n", "Remote behind commit")

    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "diverged")
    await h.service.push_branch(ENGINE_SERVER_ID, "diverged", server_root=h.server_root)
    _commit_worktree(
        h.server_root / ".onx" / "worktrees" / "diverged",
        "local.txt",
        b"local\n",
        "Local divergent commit",
    )
    h.remote.advance_branch("diverged", "remote.txt", b"remote\n", "Remote divergent commit")

    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "local-only")
    h.remote.create_branch("remote-only", "main", "remote-only.txt", b"remote\n", "Remote only")
    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "feat/spawn")

    result = await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    states = {state.branch: state for state in result.branches}

    assert states["synced"].status == "synced"
    assert states["synced"].local_sha == states["synced"].remote_sha
    assert states["ahead"].status == "ahead"
    assert states["ahead"].ahead_count == 1
    assert states["ahead"].behind_count == 0
    assert states["behind"].status == "behind"
    assert states["behind"].ahead_count == 0
    assert states["behind"].behind_count == 1
    assert states["diverged"].status == "diverged"
    assert states["diverged"].ahead_count >= 1
    assert states["diverged"].behind_count >= 1
    assert states["local-only"].status == "local_only"
    assert states["local-only"].local_sha is not None
    assert states["local-only"].remote_sha is None
    assert states["remote-only"].status == "remote_only"
    assert states["remote-only"].local_sha is None
    assert states["remote-only"].remote_sha is not None
    assert states["feat/spawn"].status == "local_only"

    feature_sha = _ref_sha(h.repo_git, "refs/heads/feat/spawn")
    assert feature_sha is not None
    pushed = await h.service.push_branch(ENGINE_SERVER_ID, "feat/spawn", server_root=h.server_root)
    feature_state = next(state for state in pushed.branches if state.branch == "feat/spawn")
    assert feature_state.status == "synced"
    assert _ref_sha(h.remote_bare, "refs/heads/feat/spawn") == feature_sha


@_POSIX_ONLY
async def test_engine_plain_jar_blobs_are_rejected_before_remote_mutation(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    branches = GitBranchService(h.layout)

    # Tip commit containing plain .jar
    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "bad-tip")
    worktree = h.server_root / ".onx" / "worktrees" / "bad-tip"
    _commit_worktree(worktree, "plugins/bad.jar", b"PK\x03\x04tip", "Add jar at tip")
    with pytest.raises(GitHubPushRejectedError) as tip_exc:
        await h.service.push_branch(ENGINE_SERVER_ID, "bad-tip", server_root=h.server_root)
    assert tip_exc.value.http_status == 409
    assert tip_exc.value.details["reason"] == "plain_jar_blob_forbidden"
    assert _ref_sha(h.remote_bare, "refs/heads/bad-tip") is None

    # Historical commit containing deleted plain .jar
    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "bad-history")
    worktree = h.server_root / ".onx" / "worktrees" / "bad-history"
    _commit_worktree(worktree, "plugins/old.jar", b"PK\x03\x04old", "Add historical jar")
    _git(["rm", "--", "plugins/old.jar"], cwd=worktree)
    _git([*_GIT_IDENTITY, "commit", "-m", "Delete historical jar"], cwd=worktree)
    with pytest.raises(GitHubPushRejectedError) as history_exc:
        await h.service.push_branch(ENGINE_SERVER_ID, "bad-history", server_root=h.server_root)
    assert history_exc.value.details["reason"] == "plain_jar_blob_forbidden"
    assert _ref_sha(h.remote_bare, "refs/heads/bad-history") is None

    # Clean branch pushes normally
    branches.create_branch(ENGINE_SERVER_ID, h.server_root, "jar-lock-clean")
    clean_sha = _ref_sha(h.repo_git, "refs/heads/jar-lock-clean")
    clean_result = await h.service.push_branch(
        ENGINE_SERVER_ID, "jar-lock-clean", server_root=h.server_root
    )
    assert clean_result.commit_sha == clean_sha
    assert _ref_sha(h.remote_bare, "refs/heads/jar-lock-clean") == clean_sha


@_POSIX_ONLY
async def test_engine_revoked_and_read_only_tokens_require_reauth_then_rotate(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)

    h.smart.state.revoked_tokens.add(h.token)
    with pytest.raises(GitHubAuthFailedError) as revoked:
        await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    assert revoked.value.needs_reauth is True
    assert revoked.value.http_status == 409
    status = await h.service.get_status(ENGINE_SERVER_ID)
    assert status.needs_reauth is True
    assert status.sync_status == "auth_failed"

    _commit_worktree(h.main_worktree, "pending.txt", b"pending\n", "Local pending commit")

    read_only = "ghp_integration_read_only_token_0002"
    h.smart.state.valid_tokens.add(read_only)
    h.smart.state.read_only_tokens.add(read_only)
    rotated = await h.service.rotate_credentials(
        ENGINE_SERVER_ID, credential_secret=read_only, server_root=h.server_root
    )
    assert rotated.auth_method == "pat"
    assert rotated.sync_status == "idle"
    _assert_engine_config_has_no_secrets(h, h.token, read_only)

    with pytest.raises(GitHubAuthFailedError) as read_only_exc:
        await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    assert read_only_exc.value.needs_reauth is True
    assert h.smart.state.receive_pack_denied >= 1

    # Failed rotation must leave previous stored ciphertext untouched.
    async with database.session_factory() as session:
        before = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
    assert before is not None
    ciphertext_before = bytes(before.credential_ciphertext)

    bad_token = "ghp_integration_revoked_bad_token_0003"
    h.smart.state.revoked_tokens.add(bad_token)
    with pytest.raises(GitHubAuthFailedError):
        await h.service.rotate_credentials(
            ENGINE_SERVER_ID, credential_secret=bad_token, server_root=h.server_root
        )
    async with database.session_factory() as session:
        after_bad = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
    assert after_bad is not None
    assert bytes(after_bad.credential_ciphertext) == ciphertext_before

    replacement = "ghp_integration_replacement_token_0004"
    h.smart.state.valid_tokens.add(replacement)
    recovered = await h.service.rotate_credentials(
        ENGINE_SERVER_ID, credential_secret=replacement, server_root=h.server_root
    )
    assert recovered.sync_status == "idle"
    assert recovered.needs_reauth is False
    _assert_engine_config_has_no_secrets(h, h.token, replacement)

    synced = await h.service.fetch_first_sync(ENGINE_SERVER_ID, server_root=h.server_root)
    assert synced.sync_status == "ahead"
    assert (await h.service.get_status(ENGINE_SERVER_ID)).needs_reauth is False


@_POSIX_ONLY
async def test_engine_webhook_enqueue_then_worker_processes_and_fails_operations(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h, webhook_secret=ENGINE_WEBHOOK_SECRET)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    previous = _engine_local_main_sha(h)
    remote_sha = h.remote.advance_main("remote.txt", b"remote\n", "Remote webhook commit")

    body = _webhook_body("refs/heads/main", previous, remote_sha)
    queued = await h.service.ingest_webhook(
        ENGINE_SERVER_ID,
        raw_body=body,
        signature_header=_signature(ENGINE_WEBHOOK_SECRET, body),
        delivery_id="delivery-success",
        event_type="push",
    )
    assert queued.status == "queued"
    assert queued.operation_id is not None
    assert _engine_local_main_sha(h) == previous

    result = await h.service.run_queued_sync_operation(
        ENGINE_SERVER_ID,
        queued.operation_id,
        delivery_id="delivery-success",
        server_root=h.server_root,
    )
    assert result.main_fast_forwarded is True
    assert _engine_local_main_sha(h) == remote_sha
    async with database.session_factory() as session:
        operation = await session.get(OperationModel, queued.operation_id)
        delivery = (
            await session.execute(
                select(GitHubWebhookDeliveryModel).where(
                    GitHubWebhookDeliveryModel.delivery_id == "delivery-success"
                )
            )
        ).scalar_one()
    assert operation is not None and operation.status == OperationStatus.COMPLETED.value
    assert delivery.status == "processed"
    assert delivery.processed_at is not None

    local_sha = _commit_worktree(h.main_worktree, "local.txt", b"local\n", "Local divergent commit")
    remote_diverged = h.remote.advance_main("remote-2.txt", b"remote\n", "Remote divergent commit")
    failed_body = _webhook_body("refs/heads/main", remote_sha, remote_diverged)
    failed_queued = await h.service.ingest_webhook(
        ENGINE_SERVER_ID,
        raw_body=failed_body,
        signature_header=_signature(ENGINE_WEBHOOK_SECRET, failed_body),
        delivery_id="delivery-conflict",
        event_type="push",
    )
    assert failed_queued.operation_id is not None
    with pytest.raises(NonFastForwardMainError):
        await h.service.run_queued_sync_operation(
            ENGINE_SERVER_ID,
            failed_queued.operation_id,
            delivery_id="delivery-conflict",
            server_root=h.server_root,
        )
    async with database.session_factory() as session:
        failed_op = await session.get(OperationModel, failed_queued.operation_id)
        failed_delivery = (
            await session.execute(
                select(GitHubWebhookDeliveryModel).where(
                    GitHubWebhookDeliveryModel.delivery_id == "delivery-conflict"
                )
            )
        ).scalar_one()
    assert failed_op is not None
    assert failed_op.status == OperationStatus.FAILED.value
    assert failed_op.failure_code == "GITHUB_NON_FAST_FORWARD_MAIN"
    assert failed_delivery.status == "failed"
    assert failed_delivery.processed_at is not None
    assert _engine_local_main_sha(h) == local_sha


@_POSIX_ONLY
async def test_engine_disconnect_preserves_history_and_disables_webhooks(
    sync_engine_harness: _EngineHarness,
) -> None:
    h = sync_engine_harness
    await _engine_connect(h)
    await h.service.push_branch(ENGINE_SERVER_ID, "main", server_root=h.server_root)
    GitBranchService(h.layout).create_branch(ENGINE_SERVER_ID, h.server_root, "feat/keep")
    await h.service.push_branch(ENGINE_SERVER_ID, "feat/keep", server_root=h.server_root)
    main_sha = _engine_local_main_sha(h)
    feature_sha = _ref_sha(h.repo_git, "refs/heads/feat/keep")
    commit_count = _git(["-C", str(h.repo_git), "rev-list", "--all", "--count"]).stdout.strip()

    result = await h.service.disconnect(
        ENGINE_SERVER_ID, purge_deliveries=True, server_root=h.server_root
    )
    assert result.disconnected is True
    assert result.local_history_preserved is True

    assert '[remote "origin"]' not in (h.repo_git / "config").read_text(encoding="utf-8")
    assert _engine_local_main_sha(h) == main_sha
    assert _ref_sha(h.repo_git, "refs/heads/feat/keep") == feature_sha
    assert (
        _git(["-C", str(h.repo_git), "rev-list", "--all", "--count"]).stdout.strip() == commit_count
    )
    assert _git(["rev-parse", "HEAD"], cwd=h.main_worktree).stdout.strip() == main_sha

    assert (await h.service.get_status(ENGINE_SERVER_ID)).connected is False
    async with database.session_factory() as session:
        connection = await SQLGitHubSyncRepository(session).get_connection(ENGINE_SERVER_ID)
        deliveries = (
            await session.execute(select(func.count()).select_from(GitHubWebhookDeliveryModel))
        ).scalar_one()
    assert connection is None
    assert deliveries == 0

    body = _webhook_body("refs/heads/main", main_sha, main_sha)
    with pytest.raises(WebhookSignatureError):
        await h.service.ingest_webhook(
            ENGINE_SERVER_ID,
            raw_body=body,
            signature_header=_signature(h.token, body),
            delivery_id="delivery-after-disconnect",
            event_type="push",
        )


# ===========================================================================
# 5. GitHub Sync API, Public Webhooks, Activity Log & RBAC
# ===========================================================================


@_POSIX_ONLY
async def test_api_unconnected_status_deploy_key_and_schema_rejects_extra(
    github_api: Any,
) -> None:
    api = github_api

    res = await api.client.get(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200, res.text
    status = res.json()
    assert status["connected"] is False
    assert status["sync_status"] == "disconnected"
    assert status["webhook_path"] is None
    assert status["generated_webhook_secret"] is None

    for body in ({}, {"comment": "ci-key"}):
        res = await api.client.post(
            f"{API_VERSIONING}/github/deploy-key/generate", json=body, headers=api.header
        )
        assert res.status_code == 201, res.text
        key = res.json()
        assert key["server_id"] == API_SERVER_ID
        assert key["public_key_openssh"].startswith("ssh-ed25519 ")
        assert "BEGIN OPENSSH PRIVATE KEY" in key["private_key_pem"]
        assert key["fingerprint_sha256"].startswith("SHA256:")

    schema_cases = [
        ("POST", "/github/deploy-key/generate", {"comment": "x", "extra": True}),
        ("POST", "/github/connect", {**_api_connect_body(), "extra": True}),
        ("POST", "/github/credentials/rotate", {"enable_webhook": False, "extra": True}),
        ("POST", "/github/push", {"branch_name": "main", "extra": True}),
    ]
    for method, path, body in schema_cases:
        res = await api.client.request(
            method, f"{API_VERSIONING}{path}", json=body, headers=api.header
        )
        assert res.status_code == 422, (path, res.text)


@_POSIX_ONLY
async def test_api_connect_one_time_secret_and_secret_hygiene(github_api: Any) -> None:
    api = github_api

    res = await api.client.post(
        f"{API_VERSIONING}/github/connect",
        json=_api_connect_body(token="ghp_api_bad_token"),
        headers=api.header,
    )
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "GITHUB_AUTH_FAILED"
    assert res.json()["details"]["needs_reauth"] is True

    connected = await _api_connect(api, enable_webhook=True)
    assert connected["connected"] is True
    assert connected["webhook_enabled"] is True
    assert connected["webhook_path"] == API_WEBHOOK_PATH
    secret = connected["generated_webhook_secret"]
    assert secret
    assert API_TOKEN not in str(connected)
    assert secret not in str(connected).replace(secret, "", 1)

    config_text = (api.repo_git / "config").read_text(encoding="utf-8")
    gitconfig_text = (api.layout.repo_dir(API_SERVER_ID) / "gitconfig").read_text(encoding="utf-8")
    for content in (config_text, gitconfig_text):
        assert API_TOKEN not in content
        remote_section = content.split('[remote "origin"]', 1)
        if len(remote_section) == 2:
            assert "@" not in remote_section[1].split("[", 1)[0]

    res = await api.client.get(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200, res.text
    status = res.json()
    assert status["connected"] is True
    assert status["generated_webhook_secret"] is None
    assert API_TOKEN not in res.text
    assert secret not in res.text

    res = await api.client.post(
        f"{API_VERSIONING}/github/connect",
        json=_api_connect_body(token=API_TOKEN),
        headers=api.header,
    )
    assert res.status_code == 409, res.text


@_POSIX_ONLY
async def test_api_push_fetch_conflicts_jar_rejection_and_revoked_pat(github_api: Any) -> None:
    api = github_api
    await _api_connect(api, enable_webhook=False)

    res = await api.client.post(
        f"{API_VERSIONING}/github/push",
        json={"branch_name": "main", "force": True},
        headers=api.header,
    )
    assert res.status_code == 422, res.text

    pushed = await _api_push_main(api)
    assert pushed["sync_status"] == "synced"
    local_main = _ref_sha(api.repo_git, "refs/heads/main")
    assert local_main is not None
    assert _ref_sha(api.remote_bare, "refs/heads/main") == local_main

    GitBranchService(api.layout).create_branch(API_SERVER_ID, api.root, "bad-jar")
    _commit_worktree(
        api.root / ".onx" / "worktrees" / "bad-jar",
        "plugins/plain.jar",
        b"PK\x03\x04plain",
        "Add plain jar to feature branch",
    )
    res = await api.client.post(
        f"{API_VERSIONING}/github/push",
        json={"branch_name": "bad-jar"},
        headers=api.header,
    )
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "GITHUB_PUSH_REJECTED"
    assert res.json()["details"]["reason"] == "plain_jar_blob_forbidden"
    assert _ref_sha(api.remote_bare, "refs/heads/bad-jar") is None

    remote_sha = api.remote.advance_main("remote.txt", b"from github\n", "Advance remote main")
    res = await api.client.post(f"{API_VERSIONING}/github/fetch", json={}, headers=api.header)
    assert res.status_code == 200, res.text
    fetched = res.json()
    assert fetched["main_fast_forwarded"] is True
    assert fetched["main_sha"] == remote_sha
    assert _ref_sha(api.repo_git, "refs/heads/main") == remote_sha
    assert (api.main_worktree / "remote.txt").read_text(encoding="utf-8") == "from github\n"

    _commit_worktree(api.main_worktree, "local.txt", b"local\n", "Local divergent commit")
    api.remote.advance_main("remote-2.txt", b"remote\n", "Remote divergent commit")
    res = await api.client.post(f"{API_VERSIONING}/github/fetch", json={}, headers=api.header)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "GITHUB_NON_FAST_FORWARD_MAIN"

    res = await api.client.get(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200
    assert res.json()["sync_status"] == "conflict"

    api.smart.state.revoked_tokens.add(API_TOKEN)
    res = await api.client.post(f"{API_VERSIONING}/github/fetch", json={}, headers=api.header)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "GITHUB_AUTH_FAILED"
    assert res.json()["details"]["needs_reauth"] is True

    res = await api.client.get(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200
    status = res.json()
    assert status["needs_reauth"] is True
    assert status["sync_status"] == "auth_failed"


@_POSIX_ONLY
async def test_api_rotation_rejects_invalid_combinations_and_recovers_reauth(
    github_api: Any,
) -> None:
    api = github_api
    await _api_connect(api, enable_webhook=True, webhook_secret=API_WEBHOOK_SECRET)

    for body in ({}, {"disable_webhook": True, "enable_webhook": True}):
        res = await api.client.post(
            f"{API_VERSIONING}/github/credentials/rotate", json=body, headers=api.header
        )
        assert res.status_code == 422, res.text

    api.smart.state.revoked_tokens.add(API_TOKEN)
    res = await api.client.post(f"{API_VERSIONING}/github/fetch", json={}, headers=api.header)
    assert res.status_code == 409, res.text
    assert res.json()["code"] == "GITHUB_AUTH_FAILED"

    api.smart.state.valid_tokens.add(API_REPLACEMENT_TOKEN)
    res = await api.client.post(
        f"{API_VERSIONING}/github/credentials/rotate",
        json={"credential_secret": API_REPLACEMENT_TOKEN},
        headers=api.header,
    )
    assert res.status_code == 200, res.text
    rotated = res.json()
    assert rotated["needs_reauth"] is False
    assert rotated["sync_status"] == "idle"
    assert rotated["generated_webhook_secret"] is None

    res = await api.client.post(
        f"{API_VERSIONING}/github/credentials/rotate",
        json={"regenerate_webhook_secret": True},
        headers=api.header,
    )
    assert res.status_code == 200, res.text
    new_secret = res.json()["generated_webhook_secret"]
    assert new_secret and new_secret != API_WEBHOOK_SECRET

    ping_body = b'{"zen":"keep it simple"}\n'
    old_res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(API_WEBHOOK_SECRET, ping_body),
            "X-GitHub-Delivery": "rotate-old-secret",
            "X-GitHub-Event": "ping",
        },
    )
    assert old_res.status_code == 401, old_res.text
    assert old_res.json()["code"] == "GITHUB_WEBHOOK_SIGNATURE_INVALID"

    new_res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(new_secret, ping_body),
            "X-GitHub-Delivery": "rotate-new-secret",
            "X-GitHub-Event": "ping",
        },
    )
    assert new_res.status_code == 200, new_res.text
    assert new_res.json()["status"] == "ignored"


@_POSIX_ONLY
async def test_api_public_webhook_hmac_async_dedupe_deliveries_and_redelivery(
    github_api: Any,
) -> None:
    api = github_api
    connected = await _api_connect(api, enable_webhook=True)
    secret = connected["generated_webhook_secret"]
    assert secret
    await _api_push_main(api)
    previous = _ref_sha(api.repo_git, "refs/heads/main")
    assert previous is not None
    remote_sha = api.remote.advance_main("webhook.txt", b"from webhook\n", "Remote webhook commit")
    body = _non_canonical_webhook_body("refs/heads/main", previous, remote_sha)
    delivery_id = "api-delivery-push-1"
    headers = {
        "Content-Type": "application/json",
        "X-Hub-Signature-256": _signature(secret, body),
        "X-GitHub-Delivery": delivery_id,
        "X-GitHub-Event": "push",
    }

    # Missing, wrong, and tampered-body signatures fail closed (401).
    res = await api.client.post(API_WEBHOOK_PATH, content=body)
    assert res.status_code == 401, res.text
    assert res.json()["code"] == "GITHUB_WEBHOOK_SIGNATURE_INVALID"

    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=body,
        headers={**headers, "X-Hub-Signature-256": "sha256=" + "0" * 64},
    )
    assert res.status_code == 401, res.text

    res = await api.client.post(API_WEBHOOK_PATH, content=body + b" ", headers=headers)
    assert res.status_code == 401, res.text

    # Non-JSON Content-Type rejected (415).
    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=b"not json",
        headers={"Content-Type": "text/plain", "X-Hub-Signature-256": "ignored"},
    )
    assert res.status_code == 415, res.text

    # Only POST on exact webhook path bypasses bearer auth.
    for method in ("GET", "DELETE"):
        res = await api.client.request(method, API_WEBHOOK_PATH)
        assert res.status_code == 401, res.text
        assert res.json()["error_code"] == "AUTHENTICATION_ERROR"

    res = await api.client.post(f"{API_WEBHOOK_PATH}/extra", json={"ref": "refs/heads/main"})
    assert res.status_code == 401, res.text
    assert res.json()["error_code"] == "AUTHENTICATION_ERROR"

    # Gate the background fetch to prove 202 returns before git fetch completes.
    api.gate.enabled = True
    res = await api.client.post(API_WEBHOOK_PATH, content=body, headers=headers)
    assert res.status_code == 202, res.text
    queued = res.json()
    assert queued["status"] == "queued"
    assert queued["deduplicated"] is False
    operation_id = queued["operation_id"]
    assert operation_id

    assert await asyncio.to_thread(api.gate.started.wait, 5.0)
    async with database.session_factory() as session:
        running = await session.get(OperationModel, operation_id)
    assert running is not None and running.status != "COMPLETED"
    delivery = await _delivery_row(API_SERVER_ID, delivery_id)
    assert delivery is not None and delivery.status == "queued"

    api.gate.enabled = False
    api.gate.release.set()
    operation = await _wait_for_operation(operation_id)
    assert operation.status == "COMPLETED"
    await _wait_for_delivery(API_SERVER_ID, delivery_id, "processed")
    assert _ref_sha(api.repo_git, "refs/heads/main") == remote_sha

    # Duplicate delivery returns 200 deduplicated.
    res = await api.client.post(API_WEBHOOK_PATH, content=body, headers=headers)
    assert res.status_code == 200, res.text
    deduped = res.json()
    assert deduped["status"] == "deduplicated"
    assert deduped["deduplicated"] is True
    assert deduped["operation_id"] == operation_id

    # Ping returns 200 ignored without an operation.
    ping_body = b'{"zen":"ping"}\n'
    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(secret, ping_body),
            "X-GitHub-Delivery": "api-delivery-ping-1",
            "X-GitHub-Event": "ping",
        },
    )
    assert res.status_code == 200, res.text
    ignored = res.json()
    assert ignored["status"] == "ignored"
    assert ignored["operation_id"] is None

    # Deliveries listing is reverse-chronological and secret/raw_payload-free.
    res = await api.client.get(f"{API_VERSIONING}/github/webhooks/deliveries", headers=api.header)
    assert res.status_code == 200, res.text
    deliveries = res.json()
    assert {item["delivery_id"] for item in deliveries} >= {delivery_id, "api-delivery-ping-1"}
    assert "raw_payload" not in res.text
    timestamps = [item["received_at"] for item in deliveries]
    assert timestamps == sorted(timestamps, reverse=True)
    assert secret not in res.text
    assert API_TOKEN not in res.text

    # Redelivery returns 202 with fresh operation and incremented redelivery_count.
    res = await api.client.post(
        f"{API_VERSIONING}/github/webhooks/deliveries/{delivery_id}/redeliver",
        json={},
        headers=api.header,
    )
    assert res.status_code == 202, res.text
    redelivered = res.json()
    assert redelivered["status"] == "queued"
    assert redelivered["redelivered"] is True
    assert redelivered["redelivery_count"] == 1
    assert redelivered["operation_id"]
    assert redelivered["operation_id"] != operation_id

    redelivery_op = await _wait_for_operation(redelivered["operation_id"])
    assert redelivery_op.status == "COMPLETED"
    redelivery_row = await _wait_for_delivery(API_SERVER_ID, delivery_id, "processed")
    assert redelivery_row.redelivery_count == 1


@_POSIX_ONLY
async def test_api_disconnect_preserves_local_history_and_purges_deliveries(
    github_api: Any,
) -> None:
    api = github_api
    connected = await _api_connect(api, enable_webhook=True)
    secret = connected["generated_webhook_secret"]
    assert secret
    await _api_push_main(api)
    main_sha = _ref_sha(api.repo_git, "refs/heads/main")
    assert main_sha is not None
    worktree_head = _git(["rev-parse", "HEAD"], cwd=api.main_worktree).stdout.strip()
    commit_count = _git(["-C", str(api.repo_git), "rev-list", "--all", "--count"]).stdout.strip()

    ping_body = b'{"zen":"disconnect"}\n'
    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(secret, ping_body),
            "X-GitHub-Delivery": "api-delivery-disconnect",
            "X-GitHub-Event": "ping",
        },
    )
    assert res.status_code == 200, res.text

    res = await api.client.delete(
        f"{API_VERSIONING}/github?purge_deliveries=true", headers=api.header
    )
    assert res.status_code == 200, res.text
    disconnected = res.json()
    assert disconnected["disconnected"] is True
    assert disconnected["local_history_preserved"] is True
    assert disconnected["purged_deliveries"] >= 1

    assert '[remote "origin"]' not in (api.repo_git / "config").read_text(encoding="utf-8")
    assert _ref_sha(api.repo_git, "refs/heads/main") == main_sha
    assert _git(["rev-parse", "HEAD"], cwd=api.main_worktree).stdout.strip() == worktree_head
    assert _git(["rev-list", "--all", "--count"], cwd=api.repo_git).stdout.strip() == commit_count

    res = await api.client.get(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200
    status = res.json()
    assert status["connected"] is False
    assert status["webhook_path"] is None

    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(secret, ping_body),
            "X-GitHub-Delivery": "api-delivery-after-disconnect",
            "X-GitHub-Event": "ping",
        },
    )
    assert res.status_code == 401, res.text
    assert res.json()["code"] == "GITHUB_WEBHOOK_SIGNATURE_INVALID"


@_POSIX_ONLY
async def test_api_activity_log_contains_all_six_github_events_without_secrets(
    github_api: Any,
) -> None:
    api = github_api
    connected = await _api_connect(api, enable_webhook=True)
    secret = connected["generated_webhook_secret"]
    assert secret
    await _api_push_main(api)

    res = await api.client.post(f"{API_VERSIONING}/github/fetch", json={}, headers=api.header)
    assert res.status_code == 200, res.text

    ping_body = b'{"zen":"activity"}\n'
    res = await api.client.post(
        API_WEBHOOK_PATH,
        content=ping_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _signature(secret, ping_body),
            "X-GitHub-Delivery": "api-delivery-activity",
            "X-GitHub-Event": "ping",
        },
    )
    assert res.status_code == 200, res.text

    res = await api.client.post(
        f"{API_VERSIONING}/github/credentials/rotate",
        json={"enable_webhook": False},
        headers=api.header,
    )
    assert res.status_code == 200, res.text

    res = await api.client.delete(f"{API_VERSIONING}/github", headers=api.header)
    assert res.status_code == 200, res.text

    res = await api.client.get(f"{API_ACTIVITY}?limit=200", headers=api.header)
    assert res.status_code == 200, res.text
    event_types = {item["event_type"] for item in res.json()["items"]}
    assert {
        "versioning.github_connected",
        "versioning.github_pushed",
        "versioning.github_synced",
        "versioning.github_webhook_received",
        "versioning.github_credentials_rotated",
        "versioning.github_disconnected",
    } <= event_types
    assert API_TOKEN not in res.text
    assert secret not in res.text
    assert API_REPLACEMENT_TOKEN not in res.text

    res = await api.client.get(f"{API_ACTIVITY}?branch=main&limit=200", headers=api.header)
    assert res.status_code == 200, res.text
    assert "versioning.github_pushed" in {item["event_type"] for item in res.json()["items"]}


@_POSIX_ONLY
async def test_api_rbac_read_only_and_unauthenticated_routes(github_api: Any) -> None:
    api = github_api
    await seed_user("u-gh-viewer", "gh_viewer", role="viewer")
    await seed_membership("mem-gh-rbac", API_SERVER_ID, "u-gh-viewer", "server_admin")
    viewer = await seed_api_key("u-gh-viewer", ["server:version:read"])

    for path in ("/github", "/github/webhooks/deliveries"):
        res = await api.client.get(f"{API_VERSIONING}{path}", headers=viewer)
        assert res.status_code != 403, (path, res.text)

    mutations: list[tuple[str, str, dict[str, Any] | None]] = [
        ("POST", "/github/deploy-key/generate", {}),
        ("POST", "/github/connect", _api_connect_body()),
        ("POST", "/github/credentials/rotate", {"enable_webhook": False}),
        ("DELETE", "/github", None),
        ("POST", "/github/fetch", {}),
        ("POST", "/github/push", {"branch_name": "main"}),
        ("POST", "/github/webhooks/deliveries/del-1/redeliver", {}),
    ]
    for method, path, body in mutations:
        kwargs: dict[str, Any] = {"headers": viewer}
        if body is not None:
            kwargs["json"] = body
        res = await api.client.request(method, f"{API_VERSIONING}{path}", **kwargs)
        assert res.status_code == 403, (method, path, res.text)

    unauthenticated: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/github", None),
        ("GET", "/github/webhooks/deliveries", None),
        *mutations,
    ]
    for method, path, body in unauthenticated:
        kwargs = {"json": body} if body is not None else {}
        res = await api.client.request(method, f"{API_VERSIONING}{path}", **kwargs)
        assert res.status_code == 401, (method, path, res.text)
        assert res.json()["error_code"] == "AUTHENTICATION_ERROR"
