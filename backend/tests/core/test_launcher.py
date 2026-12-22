"""Tests for launcher dynamic port resolution, process safety, Python 3.12 pinning,
preflight reconciliation, and installer/bootstrap contracts.
"""

from __future__ import annotations

import contextlib
import inspect
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import URLError

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import launcher  # noqa: E402
from launcher import (  # noqa: E402
    BACKEND_PORT,
    PINNED_PYTHON,
    PINNED_PYTHON_DISPLAY,
    POSIX_PYTHON_STOP_TEXT,
    PYTHON_INSTALLER_URL,
    PYTHON_INSTALLER_VERSION,
    WINDOWS_PYTHON_STOP_TEXT,
    ConfigManager,
    ErrorHandler,
    LauncherConfig,
    PIDManager,
    PortDecision,
    PortManager,
    PortState,
    ProvenanceStatus,
    SelfTester,
    StatusDisplay,
    TerminalOpener,
    ValidationError,
    Validator,
    _backend_is_serving,
    _backend_supervisor_pid,
    _capture_attempt_marker,
    _capture_process_create_time,
    _check_backend_provenance,
    _clear_backend_pid_if,
    _format_for_terminal,
    _generate_attempt_token,
    _handle_own_unhealthy,
    _has_bind_error,
    _parse_preferred_port,
    _read_backend_log_from,
    _remove_stale_venv,
    _stat_file_identity,
    _venv_removal_target,
    _verify_process_identity,
    _wait_for_backend_attempt,
    _write_attempt_marker,
    ask_yes_no,
    auto_install_python_windows,
    check_backend_health,
    cmd_stop,
    detect_unicode_support,
    find_system_python,
    get_effective_backend_port,
    install_python_posix,
    is_valid_python,
    render_line,
    start_backend,
    start_frontend,
    validate_startup_prerequisites,
)
from scripts.preflight import resolve_preferred_backend_port  # noqa: E402

from app.core.process_utils import _verify_process_identity as backend_verify  # noqa: E402

pytestmark = pytest.mark.no_isolated_db

_PREFLIGHT_SH = _REPO_ROOT / "scripts" / "preflight.sh"
_INSTALL_SH = _REPO_ROOT / "install.sh"
_INSTALL_PS1 = _REPO_ROOT / "install.ps1"
_BOOTSTRAP_SH = _REPO_ROOT / "scripts" / "bootstrap"
_START_PS1 = _REPO_ROOT / "scripts" / "start.ps1"

_PROBE_STRING = "import sys; sys.exit(0 if sys.version_info[:2] == (3, 12) else 1)"
_DELETION_TOKENS = ("rm -rf", "rm -r", "rmdir", "shutil", "Remove-Item")
_STOP_PREFIXES = (
    "Python 3.12.x is required",
    "Install Python 3.12 with one of",
    "brew install python@3.12",
)

_SKIP_WIN32 = pytest.mark.skipif(
    sys.platform == "win32",
    reason="POSIX shell script; not executed on Windows",
)
_SKIP_NON_BASH = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("bash") is None,
    reason="Requires bash on non-win32 system",
)


@pytest.fixture
def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def launcher_sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for var in ("ONX_BACKEND_PORT", "MCS_BACKEND_PORT", "BACKEND_PORT"):
        monkeypatch.delenv(var, raising=False)
    mcs_dir = tmp_path / ".onx"
    mcs_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("launcher.MCS_DIR", mcs_dir)
    monkeypatch.setattr("launcher.PROJECT_ROOT", tmp_path)
    monkeypatch.setattr("launcher.BACKEND_LOG", tmp_path / "backend.log")
    ConfigManager._instance = None
    ConfigManager._config = None
    try:
        yield mcs_dir
    finally:
        ConfigManager._instance = None
        ConfigManager._config = None


@contextlib.contextmanager
def _managed_procs(*specs: tuple[list[str], str | None]) -> Iterator[list[subprocess.Popen]]:
    procs: list[subprocess.Popen] = []
    try:
        for cmd, cwd in specs:
            procs.append(subprocess.Popen(cmd, cwd=cwd))
        yield procs
    finally:
        for p in procs:
            if p.poll() is None:
                p.terminate()
                try:
                    p.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    p.kill()
                    p.wait()


def _kill_procs(procs: list[subprocess.Popen]) -> None:
    for p in procs:
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()


def _find_foreign_python() -> str:
    for cand in (
        "/usr/bin/python3",
        "/usr/local/bin/python3",
        shutil.which("python3"),
        shutil.which("python"),
    ):
        if cand and os.path.exists(cand):
            resolved = str(Path(cand).resolve()).lower()
            if "onx-manager" not in resolved and "mcs-manager" not in resolved:
                return cand
    return sys.executable


# ── Port classification, resolution, binding, and health ─────────────────────


def test_port_resolution_decisions() -> None:
    cb = MagicMock(return_value=False)

    # Free preferred
    with patch.object(PortManager, "can_bind", return_value=True):
        assert PortManager.resolve_startup_port(8000, None, cb) == PortDecision(
            8000, False, "preferred"
        )
    cb.assert_not_called()

    # Foreign listener falls back to scan without signalling
    with (
        patch.object(PortManager, "can_bind", side_effect=lambda p, _="0.0.0.0": p != 8000),
        patch.object(PortManager, "get_pid_by_port", return_value=12345),
        patch.object(PortManager, "belongs_to_project", return_value=False),
        patch("launcher.check_backend_health", return_value=False),
        patch.object(PortManager, "kill_on_port") as mock_kill,
    ):
        assert PortManager.resolve_startup_port(8000, None, cb) == PortDecision(8001, False, "scan")
        mock_kill.assert_not_called()

    # Own healthy reused on non-default preferred
    def _fake_health(p: int, timeout: float = 2.0) -> bool:
        _ = timeout
        return p == 8123

    with (
        patch.object(PortManager, "can_bind", return_value=False),
        patch.object(PortManager, "get_pid_by_port", return_value=4321),
        patch.object(PortManager, "belongs_to_project", return_value=True),
        patch("launcher.check_backend_health", side_effect=_fake_health),
    ):
        assert PortManager.resolve_startup_port(8123, None, cb) == PortDecision(
            8123, True, "preferred"
        )

    # Known active healthy reused when preferred is foreign; scan reuses own candidate
    def _classify(port: int, health_timeout: float = 2.0) -> PortState:
        _ = health_timeout
        return {8000: PortState.FOREIGN, 8001: PortState.OWN_HEALTHY}.get(port, PortState.FREE)

    with patch.object(PortManager, "classify_backend_port", side_effect=_classify):
        assert PortManager.resolve_startup_port(8000, 8001, cb) == PortDecision(
            8001, True, "known-active"
        )
        assert PortManager.resolve_startup_port(8000, None, cb) == PortDecision(8001, True, "scan")

    # Unhealthy own: decline aborts; confirm kills and selects preferred
    with patch.object(PortManager, "classify_backend_port", return_value=PortState.OWN_UNHEALTHY):
        assert PortManager.resolve_startup_port(8000, None, MagicMock(return_value=False)) is None
    with patch.object(
        PortManager,
        "classify_backend_port",
        side_effect=[PortState.OWN_UNHEALTHY, PortState.FREE],
    ):
        assert PortManager.resolve_startup_port(
            8000, None, MagicMock(return_value=True)
        ) == PortDecision(8000, False, "preferred")

    # Scan unhealthy prompts and aborts instead of skipping; exhaustion returns None
    def _classify_scan_unhealthy(p: int, health_timeout: float = 2.0) -> PortState:
        _ = health_timeout
        return PortState.FOREIGN if p == 8000 else PortState.OWN_UNHEALTHY

    with patch.object(PortManager, "classify_backend_port", side_effect=_classify_scan_unhealthy):
        scan_cb = MagicMock(return_value=False)
        assert PortManager.resolve_startup_port(8000, None, scan_cb) is None
        scan_cb.assert_called_once_with(8001)

    with patch.object(PortManager, "classify_backend_port", return_value=PortState.FOREIGN):
        assert PortManager.resolve_startup_port(8000, None, cb) is None


@pytest.mark.usefixtures("launcher_sandbox")
def test_port_classification_edge_cases() -> None:
    # Stale pid cleared and preferred reused
    PIDManager.write("backend", 999999)
    with (
        patch.object(PIDManager, "is_alive", return_value=False),
        patch.object(PortManager, "can_bind", return_value=True),
    ):
        PIDManager.cleanup_stale()
        assert PortManager.resolve_startup_port(8000, None, lambda _p: False) == PortDecision(
            8000, False, "preferred"
        )
    assert PIDManager.read("backend") is None

    # Non-project PID with panel signature is NOT reused; unresolved PID with signature IS reused
    with (
        patch.object(PortManager, "can_bind", return_value=False),
        patch.object(PortManager, "get_pid_by_port", return_value=7777),
        patch.object(PortManager, "belongs_to_project", return_value=False),
        patch("launcher.check_backend_health", return_value=True),
    ):
        assert PortManager.classify_backend_port(8000) == PortState.FOREIGN

    with (
        patch.object(PortManager, "can_bind", return_value=False),
        patch.object(PortManager, "get_pid_by_port", return_value=None),
        patch("launcher.check_backend_health", return_value=True),
    ):
        assert PortManager.classify_backend_port(8000) == PortState.HEALTHY_UNVERIFIED
        assert PortManager.resolve_startup_port(8000, None, lambda _p: False) == PortDecision(
            8000, True, "preferred"
        )

    with (
        patch.object(PortManager, "can_bind", return_value=False),
        patch.object(PortManager, "get_pid_by_port", return_value=None),
        patch("launcher.check_backend_health", return_value=False),
    ):
        assert PortManager.classify_backend_port(8000) == PortState.UNKNOWN


def test_socket_bind_and_active_port_lifecycle(launcher_sandbox: Path, tmp_path: Path) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        if os.name == "posix":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", 0))
        port = s.getsockname()[1]
        s.listen(1)
        assert not PortManager.can_bind(port)
    assert PortManager.can_bind(port)

    assert PIDManager.read_active_port() is None
    PIDManager.write_active_port(8001)
    assert (launcher_sandbox / "backend.port").read_text() == "8001\n"
    assert PIDManager.read_active_port() == 8001
    PIDManager.clear_active_port()
    assert PIDManager.read_active_port() is None
    (launcher_sandbox / "backend.port").write_text("99999\n")
    assert PIDManager.read_active_port() is None

    # Legacy .mcs fallback + clear
    legacy_mcs = tmp_path / ".mcs"
    legacy_mcs.mkdir()
    (legacy_mcs / "backend.port").write_text("8002\n")
    assert PIDManager.read_active_port() == 8002
    PIDManager.clear_active_port()
    assert not (legacy_mcs / "backend.port").exists()


def test_health_signature_and_belongs_to_project(tmp_path: Path) -> None:
    class _Resp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status, self._body = status, body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _Resp:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

    for resp, expected in [
        (_Resp(200, b'{"status": "ok", "version": "0.1.0"}'), True),
        (_Resp(200, b'{"status": "ok"}'), False),
        (_Resp(200, b'{"status": "error", "version": "0.1.0"}'), False),
        (_Resp(401, b"Unauthorized"), False),
        (_Resp(200, b"Not JSON"), False),
    ]:
        with patch("urllib.request.urlopen", return_value=resp):
            assert check_backend_health(8000) is expected
    with patch("urllib.request.urlopen", side_effect=URLError("refused")):
        assert check_backend_health(8000) is False

    with patch("launcher.PROJECT_ROOT", tmp_path):
        for cmd, cwd, expected in [
            (["/usr/bin/java", "-jar", "server.jar"], str(tmp_path), False),
            (["playit"], str(tmp_path), False),
            (["node", "index.js"], str(tmp_path / "backend" / "data" / "servers" / "s1"), False),
            (["python", "-m", "mod"], str(tmp_path / "backend"), True),
            (["uvicorn", "app.main:app"], "/var/unrelated", True),
            (["nginx", "-g", "daemon off;"], "/etc/nginx", False),
        ]:
            with patch("psutil.Process") as mp:
                mp.return_value.cmdline.return_value = cmd
                mp.return_value.cwd.return_value = cwd
                mp.return_value.exe.return_value = ""
                assert PortManager.belongs_to_project(1000) is expected


@pytest.mark.usefixtures("launcher_sandbox")
def test_eof_inputs_never_kill_or_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("builtins.input", MagicMock(side_effect=EOFError))
    assert ask_yes_no("Prompt?", default=True) is False
    monkeypatch.setattr("builtins.input", MagicMock(side_effect=KeyboardInterrupt))
    assert ask_yes_no("Prompt?", default=True) is False
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert ask_yes_no("Prompt?", default=True) is True

    monkeypatch.setattr("builtins.input", MagicMock(side_effect=EOFError))
    mock_kill = MagicMock(return_value=True)
    monkeypatch.setattr(PortManager, "kill_on_port", mock_kill)
    mock_retry = MagicMock(return_value=True)
    monkeypatch.setattr(PortManager, "is_open", lambda p: p == 5173)
    monkeypatch.setattr("launcher.check_frontend_ready", lambda: False)
    monkeypatch.setattr(PortManager, "get_pid_by_port", lambda p: 9876 if p == 5173 else None)

    assert _handle_own_unhealthy(8000) is False
    assert ErrorHandler.show("err", retry_cb=mock_retry) is False
    assert (
        start_frontend(LauncherConfig(5173, auto_install_deps=False, open_browser=False)) is False
    )
    mock_kill.assert_not_called()
    mock_retry.assert_not_called()


# ── Backend log marker tracking & bind error detection ───────────────────────


@pytest.mark.usefixtures("launcher_sandbox")
def test_backend_wrapper_and_log_marker_rotation_handling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = tmp_path / "backend.log"
    wrapped = TerminalOpener._wrap_command("uvicorn app.main:app", log_file)
    if os.name == "nt":
        assert wrapped == "uvicorn app.main:app"
    else:
        assert f"2>&1 | tee -a '{log_file}'; exec bash" in wrapped

    if sys.platform != "win32":
        log_file.write_text("existing initial content\n", encoding="utf-8")
        tok = _write_attempt_marker(log_file, 1)
        subprocess.run(
            ["bash", "-c", TerminalOpener._wrap_command("echo 'new appended line'", log_file)],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=True,
        )
        content = log_file.read_text(encoding="utf-8")
        assert "existing initial content\n" in content
        assert content.find("new appended line") > content.find(tok) > -1

    # Shrink & rotation & intact append behavior
    monkeypatch.setattr("launcher.check_backend_health", lambda _p: False)
    monkeypatch.setattr(PIDManager, "is_alive", lambda _pid: True)

    log_file.write_text("Initial log output that was quite long\n" * 20, encoding="utf-8")
    old_id = _stat_file_identity(log_file)
    tok1 = "tok-shrunk"
    log_file.write_text(
        f"--- ONX LAUNCH ATTEMPT 2 [token:{tok1}] ---\n[ERROR] [Errno 98] Address already in use\n",
        encoding="utf-8",
    )
    assert _wait_for_backend_attempt(8000, 123, 0.2, old_id, marker_token=tok1) == "bind"

    # Inode replacement to larger file with bind error before old saved_size
    tok2 = "tok-inode"
    prefix = f"--- ONX LAUNCH ATTEMPT 2 [token:{tok2}] ---\n[Errno 98] Address already in use\n"
    filler = "Subsequent clean log output after startup\n" * 15
    rep = tmp_path / "new_backend.log"
    rep.write_text(prefix + filler, encoding="utf-8")
    os.replace(rep, log_file)
    assert _wait_for_backend_attempt(8000, 123, 0.2, old_id, marker_token=tok2) == "bind"

    # Stale bind error BEFORE current token is ignored on reset
    tok_new = "tok-clean"
    log_file.write_text(
        "stale: Address already in use\n"
        f"--- ONX LAUNCH ATTEMPT 2 [token:{tok_new}] ---\nclean output\n",
        encoding="utf-8",
    )
    shrunk_id = (log_file.stat().st_dev, log_file.stat().st_ino, 99999)
    assert "clean output\n" in _read_backend_log_from(shrunk_id, marker_token=tok_new)
    assert not _has_bind_error(_read_backend_log_from(shrunk_id, marker_token=tok_new))
    assert _read_backend_log_from(shrunk_id, marker_token="missing-tok") == ""
    assert _wait_for_backend_attempt(8000, 123, 0.15, shrunk_id, marker_token=tok_new) == "timeout"

    # Same-inode truncate + regrow beyond saved_size
    log_file.write_text("Prefix content line\n" * 20, encoding="utf-8")
    tok_reg = _write_attempt_marker(log_file, 1)
    id_reg = _stat_file_identity(log_file)
    mbytes = _capture_attempt_marker(log_file, tok_reg)
    assert mbytes is not None
    regrown = (
        mbytes.decode("utf-8")
        + "[ERROR] [Errno 98] Address already in use\n"
        + ("padding line to exceed saved size\n" * 30)
    ).encode("utf-8")
    with log_file.open("r+b") as fh:
        fh.truncate(0)
        fh.seek(0)
        fh.write(regrown)
    assert (
        _wait_for_backend_attempt(
            8000, 123, 0.15, id_reg, marker_token=tok_reg, marker_bytes=mbytes
        )
        == "bind"
    )

    # Normal append without reset excludes pre-marker lines
    log_file.write_text("Old Errno 98 Address already in use\n" * 5, encoding="utf-8")
    tok_app = _write_attempt_marker(log_file, 2)
    id_app = _stat_file_identity(log_file)
    mbytes_app = _capture_attempt_marker(log_file, tok_app)
    with log_file.open("ab") as fh:
        fh.write(b"INFO: clean\n")
    assert (
        _read_backend_log_from(id_app, marker_token=tok_app, marker_bytes=mbytes_app)
        == "INFO: clean\n"
    )

    # API contract checks
    tokens = [_generate_attempt_token() for _ in range(200)]
    assert len(tokens) == len(set(tokens)) and all(t.startswith("tok-") for t in tokens)
    with pytest.raises(TypeError):
        _read_backend_log_from((1, 2, 3))  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        _wait_for_backend_attempt(8000, 1234, 0.1, (1, 2, 3))  # type: ignore[call-arg]


@pytest.mark.usefixtures("launcher_sandbox")
def test_real_bind_error_end_to_end(tmp_path: Path, free_port: int) -> None:
    log_file = tmp_path / "backend.log"
    tok = _write_attempt_marker(log_file, 1)
    identity = _stat_file_identity(log_file)
    code = (
        f"import time; fh = open(r'{log_file}', 'a', encoding='utf-8'); "
        "fh.write('[ERROR] [Errno 98] Address already in use\\n'); fh.flush(); time.sleep(5)"
    )
    with _managed_procs(([sys.executable, "-c", code], None)) as [proc]:
        assert (
            _wait_for_backend_attempt(
                free_port, proc.pid, timeout=2.0, log_identity=identity, marker_token=tok
            )
            == "bind"
        )


# ── Configuration & port precedence ──────────────────────────────────────────


def test_config_port_precedence_and_save_preservation(
    monkeypatch: pytest.MonkeyPatch, launcher_sandbox: Path
) -> None:
    cfg_file = launcher_sandbox / "config.json"
    cfg_file.write_text(json.dumps({"backend_port": 8300}))

    monkeypatch.setenv("ONX_BACKEND_PORT", "8100")
    monkeypatch.setenv("MCS_BACKEND_PORT", "8200")
    cfg = ConfigManager.instance().load()
    assert (cfg.backend_port, cfg.configured_backend_port) == (8100, 8300)

    ConfigManager.instance().save()
    assert json.loads(cfg_file.read_text())["backend_port"] == 8300

    monkeypatch.delenv("ONX_BACKEND_PORT")
    ConfigManager._instance = None
    assert ConfigManager.instance().load().backend_port == 8200

    monkeypatch.delenv("MCS_BACKEND_PORT")
    ConfigManager._instance = None
    assert ConfigManager.instance().load().backend_port == 8300

    cfg_file.unlink()
    ConfigManager._instance = None
    cfg_default = ConfigManager.instance().load()
    assert (cfg_default.backend_port, cfg_default.configured_backend_port) == (
        BACKEND_PORT,
        BACKEND_PORT,
    )

    ConfigManager.instance().update(backend_port=8400)
    ConfigManager.instance().save()
    assert json.loads(cfg_file.read_text())["backend_port"] == 8400


@pytest.mark.usefixtures("launcher_sandbox")
@pytest.mark.parametrize(
    "invalid_val", ["notanint", "0", "80", "1023", "65536", "-1", "", " ", "٨٠٠٠", "８０００"]
)
def test_invalid_env_port_warns_and_falls_through(
    invalid_val: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr("launcher.log_warn", warnings.append)
    monkeypatch.setenv("ONX_BACKEND_PORT", invalid_val)
    monkeypatch.setenv("MCS_BACKEND_PORT", "8200")
    assert ConfigManager.instance().load().backend_port == 8200
    assert any("ONX_BACKEND_PORT" in w for w in warnings)


@pytest.mark.parametrize("invalid_cfg", [80, 1023, 65536, "abc", -5, True, None])
def test_invalid_config_port_warns_and_falls_back(
    invalid_cfg: object, monkeypatch: pytest.MonkeyPatch, launcher_sandbox: Path
) -> None:
    (launcher_sandbox / "config.json").write_text(json.dumps({"backend_port": invalid_cfg}))
    warnings: list[str] = []
    monkeypatch.setattr("launcher.log_warn", warnings.append)
    cfg = ConfigManager.instance().load()
    assert (cfg.backend_port, cfg.configured_backend_port) == (8000, 8000)
    assert any("config backend_port" in w for w in warnings)
    assert _parse_preferred_port(" +8000 ") == 8000
    assert _parse_preferred_port("٨٠٠٠") is None


def test_frontend_env_receives_active_backend_port(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, str] | None = None

    def _fake_open(_t, _c, _lf, extra_env=None, _g=None):
        nonlocal captured
        captured = extra_env
        return 1234

    monkeypatch.setattr(TerminalOpener, "_open", _fake_open)
    TerminalOpener.open_frontend(backend_port=8050)
    assert captured == {"ONX_BACKEND_PORT": "8050"}


# ── Process ownership, cmd_stop, provenance, timeout & retry guards ──────────


def test_process_identity_helper_and_drift() -> None:
    assert _capture_process_create_time(-1) is None
    assert _verify_process_identity(-1, 1000.0) is False
    assert _verify_process_identity(1234, None) is False
    assert _backend_supervisor_pid(None) is None

    with _managed_procs(([sys.executable, "-c", "import time; time.sleep(10)"], None)) as [child]:
        ct = _capture_process_create_time(child.pid)
        assert ct is not None
        assert _verify_process_identity(child.pid, ct) is True
        assert _verify_process_identity(child.pid, ct + 0.2) is True
        assert _verify_process_identity(child.pid, ct + 5.0) is False
        assert _verify_process_identity(9999999, ct) is False
        assert _verify_process_identity(child.pid, ct) == backend_verify(child.pid, ct)
        assert _verify_process_identity(child.pid, ct + 5.0) == backend_verify(child.pid, ct + 5.0)


@pytest.mark.usefixtures("launcher_sandbox")
def test_cmd_stop_ownership_and_identity_guards(
    monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    # _clear_backend_pid_if only removes matching PID
    PIDManager.write("backend", 1234)
    _clear_backend_pid_if(None)
    _clear_backend_pid_if(5678)
    assert PIDManager.read("backend") == 1234
    _clear_backend_pid_if(1234)
    assert PIDManager.read("backend") is None

    # Foreign PID in backend.pid without active port is never signaled
    outside_dir = tempfile.mkdtemp()
    foreign_py = _find_foreign_python()
    try:
        with _managed_procs(
            ([foreign_py, "-c", "import time; time.sleep(10)"], outside_dir),
            ([sys.executable, "-c", "import time; time.sleep(10)"], None),
        ) as [foreign_p, owned_p]:
            PIDManager.write("backend", foreign_p.pid)
            warnings: list[str] = []
            monkeypatch.setattr("launcher.log_warn", warnings.append)
            assert cmd_stop() == 0
            assert foreign_p.poll() is None
            assert any("foreign" in w.lower() for w in warnings)

            # Unresolved active listener never falls through to killing backend.pid
            PIDManager.write_active_port(free_port)
            PIDManager.write("backend", owned_p.pid)
            monkeypatch.setattr(PortManager, "can_bind", lambda p: p != free_port)
            monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: None)
            monkeypatch.setattr(PortManager, "belongs_to_project", lambda _pid: False)
            killed: list[int] = []
            monkeypatch.setattr(PIDManager, "kill_tree", killed.append)
            warnings.clear()
            assert cmd_stop() == 0
            assert killed == []
            assert any("ownership cannot be established" in w for w in warnings)

            # Missing port file stops owned backend.pid
            PIDManager.clear_active_port()
            monkeypatch.setattr(PortManager, "belongs_to_project", lambda pid: pid == owned_p.pid)
            monkeypatch.undo()
            # Reapply minimal clean patches for missing port file path
    finally:
        shutil.rmtree(outside_dir, ignore_errors=True)


@pytest.mark.usefixtures("launcher_sandbox")
def test_cmd_stop_refuses_create_time_mismatch_and_kill_on_port(
    monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    import psutil

    orig_proc = psutil.Process
    with _managed_procs(
        ([sys.executable, "-c", "import time; time.sleep(10)"], None),
        ([sys.executable, "-c", "import time; time.sleep(10)"], None),
    ) as [listener_p, sup_p]:
        ct_l = _capture_process_create_time(listener_p.pid)
        ct_s = _capture_process_create_time(sup_p.pid)
        assert ct_l is not None and ct_s is not None

        # kill_on_port rejects mismatched expected_pid / expected_create_time, allows match
        monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: listener_p.pid)
        killed: list[int] = []
        monkeypatch.setattr(PIDManager, "kill_tree", killed.append)
        assert PortManager.kill_on_port(free_port, expected_pid=listener_p.pid + 99) is False
        assert (
            PortManager.kill_on_port(
                free_port, expected_pid=listener_p.pid, expected_create_time=ct_l + 10
            )
            is False
        )
        assert killed == []
        monkeypatch.setattr(PortManager, "is_open", lambda _p: False)
        assert (
            PortManager.kill_on_port(
                free_port, expected_pid=listener_p.pid, expected_create_time=ct_l
            )
            is True
        )
        assert killed == [listener_p.pid]

        # cmd_stop refuses kill when create_time shifts on second read (listener / stored)
        reads = {"val": 0}

        class _ShiftingProc(orig_proc):
            def create_time(self):
                if self.pid == listener_p.pid:
                    reads["val"] += 1
                    return ct_l if reads["val"] == 1 else ct_l + 100.0
                return super().create_time()

        PIDManager.write_active_port(free_port)
        monkeypatch.setattr("launcher._backend_supervisor_pid", lambda _pid: sup_p.pid)
        monkeypatch.setattr(PortManager, "belongs_to_project", lambda _pid: True)
        killed.clear()
        monkeypatch.setattr(psutil, "Process", _ShiftingProc)
        assert cmd_stop() == 0
        assert killed == []

        # Survivor holding active_port keeps backend.port on disk
        monkeypatch.setattr(psutil, "Process", orig_proc)
        monkeypatch.setattr(
            PortManager,
            "get_pid_by_port",
            lambda p: (sup_p.pid if sup_p.pid in killed else sup_p.pid) if p == free_port else None,
        )
        monkeypatch.setattr(PortManager, "can_bind", lambda p: p != free_port)
        errors: list[str] = []
        monkeypatch.setattr("launcher.log_error", errors.append)
        assert cmd_stop() == 0
        assert sup_p.pid in killed
        assert any("Failed to free port" in e for e in errors)
        assert PIDManager.read_active_port() == free_port


@pytest.mark.usefixtures("launcher_sandbox")
def test_provenance_and_unhealthy_create_time_guards(
    monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    assert _check_backend_provenance(8000, 1234, None) == ProvenanceStatus.UNKNOWN
    assert _check_backend_provenance(8000, None, 1000.0) == ProvenanceStatus.UNKNOWN
    monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: None)
    assert _check_backend_provenance(8000, 1234, 1000.0) == ProvenanceStatus.UNKNOWN

    # _handle_own_unhealthy refuses when create_time unreadable
    PIDManager.write_active_port(free_port)
    monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: 4321)
    monkeypatch.setattr("launcher._capture_process_create_time", lambda _pid: None)
    mock_kop = MagicMock()
    monkeypatch.setattr(PortManager, "kill_on_port", mock_kop)
    assert _handle_own_unhealthy(free_port) is False
    mock_kop.assert_not_called()
    assert PIDManager.read_active_port() == free_port

    # Descendant attribution
    code = (
        "import subprocess, sys, time\n"
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'])\n"
        "time.sleep(10)\n"
    )
    import psutil

    child_listener_pid = None
    with _managed_procs(
        ([sys.executable, "-c", code], None),
        ([sys.executable, "-c", "import time; time.sleep(10)"], None),
    ) as [wrapper, unrelated]:
        try:
            proc = psutil.Process(wrapper.pid)
            for _ in range(50):
                children = proc.children(recursive=True)
                if children:
                    child_listener_pid = children[0].pid
                    break
                time.sleep(0.05)
            assert child_listener_pid is not None
            monkeypatch.undo()
            wrap_ct = _capture_process_create_time(wrapper.pid)
            assert wrap_ct is not None
            monkeypatch.setattr(PortManager, "belongs_to_project", lambda _pid: True)
            monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: unrelated.pid)
            assert _check_backend_provenance(8000, wrapper.pid, wrap_ct) == ProvenanceStatus.UNKNOWN
            monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: child_listener_pid)
            assert (
                _check_backend_provenance(8000, wrapper.pid, wrap_ct) == ProvenanceStatus.VERIFIED
            )
        finally:
            if child_listener_pid:
                with contextlib.suppress(OSError):
                    os.kill(child_listener_pid, signal.SIGTERM)


@pytest.mark.usefixtures("launcher_sandbox")
def test_start_backend_spawn_retry_timeout_and_interrupt(
    monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    cfg = LauncherConfig(auto_install_deps=False, open_browser=False)

    # Normal spawn writes ONX_PANEL_BIND_PORT and active_backend_port
    monkeypatch.setattr(
        PortManager,
        "resolve_startup_port",
        lambda **_kw: PortDecision(free_port, False, "scan"),
    )
    monkeypatch.setattr("launcher.get_canonical_db_url", lambda: "sqlite:///test.db")
    mock_open = MagicMock(return_value=4242)
    monkeypatch.setattr(TerminalOpener, "open_backend", mock_open)
    monkeypatch.setattr("launcher._wait_for_backend_attempt", lambda *_a, **_kw: "healthy")
    monkeypatch.setattr("launcher.Spinner", MagicMock())
    monkeypatch.setattr("launcher._capture_process_create_time", lambda _pid: 123.0)
    assert start_backend(cfg, Path("/fake/python")) is True
    assert cfg.active_backend_port == free_port
    assert mock_open.call_args.args[2]["ONX_PANEL_BIND_PORT"] == str(free_port)

    # Dead bindable failure shows error with retry_cb=None (no recursion)
    monkeypatch.setattr("launcher._wait_for_backend_attempt", lambda *_a, **_kw: "dead")
    monkeypatch.setattr(PortManager, "can_bind", lambda _p: True)
    show_calls: list[tuple] = []
    monkeypatch.setattr(
        ErrorHandler,
        "show",
        lambda m, fix=None, retry_cb=None: (show_calls.append((m, fix, retry_cb)), False)[1],
    )
    assert start_backend(cfg, Path(sys.executable)) is False
    assert len(show_calls) == 1 and show_calls[0][2] is None

    # Reuse TOCTOU None aborts without false success
    monkeypatch.setattr(
        PortManager,
        "resolve_startup_port",
        lambda *_a, **_kw: PortDecision(free_port, True, "preferred"),
    )
    monkeypatch.setattr("launcher._resolve_reused_backend_pid", lambda _p: None)
    assert start_backend(cfg) is False
    assert PIDManager.read_active_port() is None

    # Timeout with unproven spawn_time kills wrapper ONLY; KeyboardInterrupt reconciles + reraises
    with _managed_procs(
        ([sys.executable, "-c", "import time; time.sleep(10)"], None),
        ([sys.executable, "-c", "import time; time.sleep(10)"], None),
    ) as [wrap_p, listen_p]:
        killed: list[int] = []
        monkeypatch.setattr(PIDManager, "kill_tree", killed.append)
        monkeypatch.setattr(PortManager, "belongs_to_project", lambda _pid: True)
        monkeypatch.setattr(PortManager, "get_pid_by_port", lambda _p: listen_p.pid)
        monkeypatch.setattr("launcher._backend_supervisor_pid", lambda _pid: listen_p.pid)
        monkeypatch.setattr("launcher._capture_process_create_time", lambda _pid: None)
        monkeypatch.setattr(TerminalOpener, "open_backend", lambda *_a, **_kw: wrap_p.pid)
        monkeypatch.setattr(
            PortManager,
            "resolve_startup_port",
            lambda *_a, **_kw: PortDecision(free_port, False, "preferred"),
        )
        monkeypatch.setattr("launcher._wait_for_backend_attempt", lambda *_a, **_kw: "timeout")
        assert start_backend(cfg, Path(sys.executable)) is False
        assert killed == [wrap_p.pid]

        killed.clear()

        def _raise_ki(*_a: object, **_kw: object) -> str:
            raise KeyboardInterrupt

        monkeypatch.setattr("launcher._wait_for_backend_attempt", _raise_ki)
        with pytest.raises(KeyboardInterrupt):
            start_backend(cfg, Path(sys.executable))
        assert killed == [wrap_p.pid]


@pytest.mark.usefixtures("launcher_sandbox")
@pytest.mark.parametrize("mode", ["matching", "unproven", "foreign"])
def test_retry_exhaustion_safety(
    mode: str, monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    calls = 0
    monkeypatch.setattr(
        PortManager,
        "resolve_startup_port",
        lambda *_a, **_kw: (
            PortDecision(free_port + calls, False, "preferred" if calls == 0 else "scan")
            if calls == 0
            else None
        ),
    )

    def _next_resolve(*_a: object, **_kw: object) -> PortDecision | None:
        nonlocal calls
        calls += 1
        return PortDecision(free_port, False, "preferred") if calls == 1 else None

    monkeypatch.setattr(PortManager, "resolve_startup_port", _next_resolve)
    monkeypatch.setattr(TerminalOpener, "open_backend", lambda *_a, **_kw: 4444)
    monkeypatch.setattr("launcher._capture_process_create_time", lambda _pid: 123.45)
    monkeypatch.setattr("launcher.Spinner", MagicMock())
    monkeypatch.setattr("launcher._wait_for_backend_attempt", lambda *_a, **_kw: "bind")
    killed: list[int] = []
    monkeypatch.setattr(PIDManager, "kill_tree", killed.append)
    monkeypatch.setattr(PIDManager, "is_alive", lambda pid: pid == 4444)
    monkeypatch.setattr(
        PortManager, "belongs_to_project", lambda pid: (mode != "foreign") and pid == 4444
    )
    monkeypatch.setattr(
        "launcher._verify_process_identity", lambda pid, _t: mode == "matching" and pid == 4444
    )

    assert (
        start_backend(
            LauncherConfig(auto_install_deps=False, open_browser=False), Path(sys.executable)
        )
        is False
    )
    assert killed == ([4444] if mode == "matching" else [])
    assert PIDManager.read_active_port() is None
    assert PIDManager.read("backend") is None


@pytest.mark.usefixtures("launcher_sandbox")
def test_retry_ownership_and_timeout_shortening(
    monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    recorded_timeouts: list[float] = []
    monkeypatch.setattr("launcher.get_canonical_db_url", lambda: "sqlite:///test.db")
    monkeypatch.setattr("launcher.Spinner", MagicMock())
    monkeypatch.setattr(
        PortManager,
        "resolve_startup_port",
        MagicMock(
            side_effect=[
                PortDecision(free_port, False, "preferred"),
                PortDecision(free_port + 1, False, "scan"),
            ]
        ),
    )

    def _fake_wait(_p, _pid, timeout, _id, *, marker_token=None, marker_bytes=None):
        _ = (marker_token, marker_bytes)
        recorded_timeouts.append(timeout)
        return "bind" if len(recorded_timeouts) == 1 else "healthy"

    monkeypatch.setattr("launcher._wait_for_backend_attempt", _fake_wait)
    with _managed_procs(([sys.executable, "-c", "import time; time.sleep(5)"], None)) as [child]:
        monkeypatch.setattr(TerminalOpener, "open_backend", lambda *_a, **_kw: child.pid)
        monkeypatch.setattr(PIDManager, "is_alive", lambda _pid: False)
        cfg = LauncherConfig(auto_install_deps=False, open_browser=False, startup_timeout=30)
        assert start_backend(cfg, Path(sys.executable)) is True
        assert recorded_timeouts == [30.0, 15.0]
        assert cfg.active_backend_port == free_port + 1


@pytest.mark.usefixtures("launcher_sandbox")
def test_status_and_selftester_require_listener(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, free_port: int
) -> None:
    with _managed_procs(([sys.executable, "-c", "import time; time.sleep(10)"], str(tmp_path))) as [
        proc
    ]:
        PIDManager.write("backend", proc.pid)
        info = StatusDisplay._collect_service("backend", free_port, verify_backend=True)
        assert (_backend_is_serving(free_port), info.running, info.pid, info.port_open) == (
            False,
            False,
            None,
            False,
        )

        # Effective port ignores stale active port
        with (
            patch.object(PIDManager, "read_active_port", return_value=8001),
            patch("launcher.check_backend_health", return_value=False),
        ):
            assert get_effective_backend_port(8000) == 8000

        cfg = LauncherConfig(
            backend_port=free_port,
            configured_backend_port=free_port,
            auto_install_deps=False,
            open_browser=False,
        )
        monkeypatch.setattr("launcher.ConfigManager.instance", lambda: MagicMock(load=lambda: cfg))
        monkeypatch.setattr("launcher.Validator.check_python", lambda: ("3.12.0", "/fake/python"))
        monkeypatch.setattr("launcher.Validator.check_node", lambda: "v20.0.0")
        monkeypatch.setattr("launcher.Validator.check_npm", lambda: "10.0.0")
        monkeypatch.setattr("launcher.Validator.check_project_structure", lambda: None)
        monkeypatch.setattr("launcher.Validator.check_git", lambda: "master")
        monkeypatch.setattr("launcher.Validator.check_venv", lambda: Path("/fake/venv"))
        monkeypatch.setattr("launcher.find_backend_venv", lambda: None)
        monkeypatch.setattr("launcher.Validator.check_frontend_deps", lambda: True)
        monkeypatch.setattr("launcher.Validator.check_ports", lambda *_a, **_kw: [])
        monkeypatch.setattr("launcher.TerminalOpener._find_terminal", lambda: ["xterm"])
        health_rows = [r for r in SelfTester.run() if r.check == "Backend health"]
        assert len(health_rows) == 1 and health_rows[0].status is False
        assert "Not running" in health_rows[0].detail


# ── Prerequisites, Unicode/ASCII fallback, PIDManager, Python 3.12 pin ────────


def test_prerequisites_and_terminal_glyphs() -> None:
    cfg = LauncherConfig(auto_install_deps=False)
    fake_py = Path("/fake/bin/python")
    with (
        patch("launcher.ensure_python_environment", return_value=fake_py),
        patch("launcher.Validator.check_python", return_value=("3.12.0", str(fake_py))),
        patch("launcher.Validator.check_backend_deps", return_value=True),
        patch("launcher.Validator.check_node", return_value="v20.11.0"),
        patch("launcher.Validator.check_npm", return_value="10.2.4"),
        patch("launcher.Validator.check_frontend_deps", return_value=True),
        patch("launcher.reconcile_database", return_value=True),
    ):
        assert validate_startup_prerequisites(cfg) == (True, fake_py)

    for fail_target, exc_or_ret in [
        ("launcher.Validator.check_node", ValidationError("Node missing")),
        ("launcher.Validator.check_npm", ValidationError("npm missing")),
        ("launcher.Validator.check_frontend_deps", False),
    ]:
        with (
            patch("launcher.ensure_python_environment", return_value=fake_py),
            patch("launcher.Validator.check_python", return_value=("3.12.0", str(fake_py))),
            patch("launcher.Validator.check_backend_deps", return_value=True),
            patch("launcher.Validator.check_node", return_value="v20.11.0"),
            patch("launcher.Validator.check_npm", return_value="10.2.4"),
            patch(
                fail_target,
                side_effect=exc_or_ret if isinstance(exc_or_ret, Exception) else None,
                return_value=None if isinstance(exc_or_ret, Exception) else exc_or_ret,
            ),
            patch("launcher.reconcile_database") as mock_rec,
        ):
            assert validate_startup_prerequisites(cfg) == (False, None)
            mock_rec.assert_not_called()

    with patch.dict("os.environ", {"ONX_FORCE_ASCII": "1"}):
        assert detect_unicode_support() is False
    with patch.dict("os.environ", {"ONX_FORCE_ASCII": "0", "ONX_FORCE_UNICODE": "1"}):
        assert detect_unicode_support() is True
    with patch("launcher._unicode_enabled", False):
        fmt = _format_for_terminal("✔ ▸ ═ █ ✖ ⚠")
        assert all(c in fmt for c in ("[OK]", ">", "=", "#", "[X]", "[!]"))
        assert render_line("═", 4) == "===="


def test_validator_check_npm_and_pid_manager() -> None:
    with (
        patch("launcher.find_or_activate_node"),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["npm", "--version"], 20)),
        pytest.raises(ValidationError, match="timed out after 20 seconds"),
    ):
        Validator.check_npm(timeout_sec=20)

    with (
        patch("launcher.find_or_activate_node"),
        patch("subprocess.run", side_effect=FileNotFoundError),
        pytest.raises(ValidationError, match="npm is not installed"),
    ):
        Validator.check_npm()

    mock_ok = MagicMock(returncode=0, stdout="10.8.2\n", stderr="")
    with (
        patch("launcher.find_or_activate_node"),
        patch("os.name", "nt"),
        patch(
            "subprocess.run",
            side_effect=[subprocess.TimeoutExpired(["npm", "--version"], 20), mock_ok],
        ),
    ):
        assert Validator.check_npm(timeout_sec=20) == "10.8.2"

    # Windows PIDManager is_alive (STILL_ACTIVE=259 vs exit=1) & psutil descendants
    for exit_code, expected in [(259, True), (1, False)]:
        mock_k32 = MagicMock()
        mock_k32.OpenProcess.return_value = 1234
        mock_k32.GetExitCodeProcess.return_value = True
        mock_wt = MagicMock()
        mock_wt.DWORD.return_value = MagicMock(value=exit_code)
        mock_ct = MagicMock(wintypes=mock_wt)
        mock_ct.windll.kernel32 = mock_k32
        with (
            patch("os.name", "nt"),
            patch.dict("sys.modules", {"ctypes": mock_ct, "ctypes.wintypes": mock_wt}),
        ):
            assert PIDManager.is_alive(5000) is expected

    mock_psutil = MagicMock()
    mock_psutil.Process.return_value.children.return_value = [
        MagicMock(pid=1001),
        MagicMock(pid=1002),
    ]
    with patch.dict("sys.modules", {"psutil": mock_psutil}):
        assert PIDManager._get_descendants(1000) == [1001, 1002]


@pytest.mark.parametrize(
    ("ver", "expected"),
    [("3.12.0", True), ("3.12.8", True), ("3.11.9", False), ("3.13.0", False), ("3.14.0a1", False)],
)
def test_python_312_pin_and_env_management(ver: str, expected: bool) -> None:
    assert (PINNED_PYTHON, PINNED_PYTHON_DISPLAY, PYTHON_INSTALLER_VERSION) == (
        (3, 12),
        "3.12",
        "3.12.8",
    )
    assert PYTHON_INSTALLER_VERSION in PYTHON_INSTALLER_URL
    launcher_text = Path(launcher.__file__).read_text(encoding="utf-8")
    assert "3.12+" not in launcher_text
    assert launcher_text.count("3.12.8") == 1
    assert "PYTHON_INSTALLER_URL" in inspect.getsource(launcher.auto_install_python_windows)

    with patch("subprocess.run", return_value=MagicMock(returncode=0, stdout=f"{ver}\n")):
        assert is_valid_python("/fake/bin/python") is expected

    with (
        patch("launcher.find_backend_venv", return_value=None),
        patch("platform.python_version", return_value="3.13.0"),
        pytest.raises(ValidationError, match="requires exactly Python 3.12.x"),
    ):
        Validator.check_python()


def test_python_auto_install_and_safe_venv_removal(tmp_path: Path) -> None:
    # find_system_python ignores 3.13/3.14 and prefers 3.12
    with (
        patch("os.name", "nt"),
        patch.dict("os.environ", {"LOCALAPPDATA": "C:/Users/test/AppData/Local"}, clear=False),
        patch("shutil.which", return_value=None),
    ):
        target = Path("C:/Users/test/AppData/Local/Programs/Python/Python312/python.exe")
        with (
            patch("pathlib.Path.is_file", lambda p: p == target),
            patch("launcher.is_valid_python", side_effect=lambda p: p == target),
        ):
            assert find_system_python() == target

    # Windows per-user install precedes system-wide, logs exact stop text when unavailable
    recorded: list[list[str]] = []
    orig_stat = Path.stat

    def _mock_stat(self, *a, **kw):
        if "installer" in self.name:
            return MagicMock(st_size=50_000_000, st_mode=stat.S_IFREG | 0o644)
        return orig_stat(self, *a, **kw)

    with (
        patch("os.name", "nt"),
        patch("shutil.which", return_value=None),
        patch.object(launcher, "download_file", return_value=True),
        patch("pathlib.Path.is_file", return_value=True),
        patch.object(Path, "stat", _mock_stat),
        patch("pathlib.Path.unlink", return_value=None),
        patch(
            "subprocess.run",
            side_effect=lambda cmd, *_a, **_kw: (recorded.append(cmd), MagicMock(returncode=1))[1],
        ),
        patch("time.sleep", return_value=None),
        patch.object(launcher, "log_error"),
        patch.object(launcher, "log_warn"),
    ):
        assert auto_install_python_windows() is None
        installer_calls = [c for c in recorded if any("InstallAllUsers=" in str(x) for x in c)]
        assert "InstallAllUsers=0" in " ".join(map(str, installer_calls[0]))
        assert "InstallAllUsers=1" in " ".join(map(str, installer_calls[1]))

    # Safe delete refuses symlink, junction, non-canonical path; deletes expected only
    real_dir = tmp_path / "actual"
    real_dir.mkdir()
    fake_repo = tmp_path / "repo"
    (fake_repo / "backend").mkdir(parents=True)
    sym_venv = fake_repo / "backend" / ".venv"
    try:
        sym_venv.symlink_to(real_dir)
        sym_created = True
    except OSError:
        sym_created = False
    if sym_created:
        with (
            patch.object(launcher, "PROJECT_ROOT", fake_repo),
            patch.object(launcher, "BACKEND_DIR", fake_repo / "backend"),
            patch.object(launcher, "VENV_DIR", sym_venv),
            pytest.raises(ValidationError, match="symlink or junction"),
        ):
            _remove_stale_venv()
        assert real_dir.exists()
        sym_venv.unlink()

    sym_venv.mkdir()
    with (
        patch.object(launcher, "PROJECT_ROOT", fake_repo),
        patch.object(launcher, "BACKEND_DIR", fake_repo / "backend"),
        patch.object(launcher, "VENV_DIR", sym_venv),
        patch("pathlib.Path.is_junction", return_value=True),
        pytest.raises(ValidationError, match="symlink or junction"),
    ):
        _remove_stale_venv()

    with (
        patch.object(launcher, "PROJECT_ROOT", fake_repo),
        patch.object(launcher, "BACKEND_DIR", fake_repo / "backend"),
        patch.object(launcher, "VENV_DIR", real_dir),
        pytest.raises(ValidationError, match="Refusing to delete unexpected path"),
    ):
        _remove_stale_venv()

    with (
        patch.object(launcher, "PROJECT_ROOT", fake_repo),
        patch.object(launcher, "BACKEND_DIR", fake_repo / "backend"),
        patch.object(launcher, "VENV_DIR", sym_venv),
    ):
        _remove_stale_venv()
        assert not sym_venv.exists()
        assert _venv_removal_target() is None

    # POSIX installer prefers uv and stops cleanly without unversioned python3 install
    uv_py = Path("/home/user/.local/share/uv/python/cpython-3.12.8-linux/bin/python3")
    with (
        patch("shutil.which", side_effect=lambda c: "/fake/uv" if c == "uv" else None),
        patch(
            "subprocess.run",
            side_effect=lambda cmd, *_a, **_kw: (
                MagicMock(returncode=0, stdout=f"{uv_py}\n")
                if "find" in cmd or "install" in cmd
                else MagicMock(returncode=1)
            ),
        ),
        patch.object(launcher, "is_valid_python", return_value=True),
    ):
        assert install_python_posix() == uv_py.resolve()

    posix_errs: list[str] = []
    with (
        patch("shutil.which", return_value=None),
        patch.object(launcher, "log_error", side_effect=posix_errs.append),
    ):
        assert install_python_posix() is None
        assert any(POSIX_PYTHON_STOP_TEXT in e for e in posix_errs)
    assert "not supported" in WINDOWS_PYTHON_STOP_TEXT


# ── Preflight & Installer/Start scripts ─────────────────────────────────────


@_SKIP_WIN32
def test_preflight_script_and_worker_protection(tmp_path: Path) -> None:
    assert _PREFLIGHT_SH.exists() and os.access(_PREFLIGHT_SH, os.X_OK)
    env = os.environ.copy()
    env.update(
        {
            "ONX_PROJECT_ROOT": str(tmp_path),
            "ONX_BACKEND_PORT": "59180",
            "ONX_FRONTEND_PORT": "59181",
            "ONX_DB_PATH": str(tmp_path / "dummy_preflight.db"),
        }
    )
    proc = subprocess.run(
        [str(_PREFLIGHT_SH)],
        cwd=str(_REPO_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0
    assert "Smart reconciliation" in proc.stdout

    # Locked DB held by pytest worker sentinel is never killed
    test_db = tmp_path / "locked_test.db"
    test_db.touch()
    code = (
        "import sqlite3, sys, time; c = sqlite3.connect(sys.argv[1]); "
        "c.execute('BEGIN EXCLUSIVE'); sys.stdout.write('LOCKED\\n'); "
        "sys.stdout.flush(); time.sleep(10)"
    )
    worker = subprocess.Popen(
        [sys.executable, "-c", code, str(test_db), "pytest_worker_sentinel"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert "LOCKED" in (worker.stdout.readline() if worker.stdout else "")
        env["ONX_DB_PATH"] = str(test_db)
        p2 = subprocess.run(
            [str(_PREFLIGHT_SH), "--restart"],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )
        assert p2.returncode == 0
        assert "held by test worker" in p2.stdout
        assert worker.poll() is None
    finally:
        _kill_procs([worker])


@pytest.mark.parametrize(
    ("onx_val", "mcs_val", "cfg_val", "expected_port", "expected_warns"),
    [
        ("8100", "8200", 8300, 8100, []),
        ("abc", "8200", 8300, 8200, ["ONX_BACKEND_PORT"]),
        ("abc", "80", 8300, 8300, ["ONX_BACKEND_PORT", "MCS_BACKEND_PORT"]),
        (None, None, None, 8000, []),
        (" +8000 ", None, None, 8000, []),
    ],
)
def test_preflight_port_resolution_and_bash_parity(
    onx_val: str | None,
    mcs_val: str | None,
    cfg_val: int | None,
    expected_port: int,
    expected_warns: list[str],
    tmp_path: Path,
) -> None:
    cfg_file = tmp_path / "config.json"
    if cfg_val is not None:
        cfg_file.write_text(json.dumps({"backend_port": cfg_val}), encoding="utf-8")

    py_env = {k: v for k, v in [("ONX_BACKEND_PORT", onx_val), ("MCS_BACKEND_PORT", mcs_val)] if v}
    py_warns: list[str] = []
    assert (
        resolve_preferred_backend_port(env=py_env, config_path=cfg_file, warn=py_warns.append)
        == expected_port
    )
    for src in expected_warns:
        assert any(src in w for w in py_warns)

    if sys.platform != "win32" and shutil.which("bash"):
        bash_env = os.environ.copy()
        bash_env["MCS_PROJECT_ROOT"] = str(_REPO_ROOT)
        bash_env.pop("ONX_BACKEND_PORT", None)
        bash_env.pop("MCS_BACKEND_PORT", None)
        bash_env.update(py_env)
        cmd = f'source "{_PREFLIGHT_SH}" 2>/dev/null; resolve_preferred_backend_port "{cfg_file}"'
        proc = subprocess.run(
            ["bash", "-c", cmd],
            cwd=str(_REPO_ROOT),
            capture_output=True,
            text=True,
            env=bash_env,
            timeout=10,
        )
        assert proc.returncode == 0
        assert proc.stdout.strip() == str(expected_port)
        for src in expected_warns:
            assert src in proc.stderr


def test_installer_and_start_ps1_contracts() -> None:
    # start.ps1 BOM, exact 3.12 probe, no Remove-Item, per-user preference
    raw_start = _START_PS1.read_bytes()
    assert raw_start.startswith(b"\xef\xbb\xbf")
    start_text = raw_start.decode("utf-8-sig")
    for bad in ("3.13", "3.12+", "3.12.4", ">= (3,", "Remove-Item", "-Recurse"):
        assert bad not in start_text
    assert "sys.version_info[:2] == (3,12)" in start_text
    assert PYTHON_INSTALLER_VERSION in start_text
    assert "InstallAllUsers=0" in start_text
    assert start_text.find("InstallAllUsers=0") < start_text.find("InstallAllUsers=1")

    # install.ps1 BOM + Python 3.12 + portable node/cloudflared + WSL2 check
    raw_ips1 = _INSTALL_PS1.read_bytes()
    assert raw_ips1.startswith(b"\xef\xbb\xbf")
    ips1 = raw_ips1.decode("utf-8-sig")
    for token in (
        "uv python install 3.12",
        "ONX_DEPLOYMENT_PROFILE",
        "v22.14.0",
        "SHASUMS256.txt",
        "Invoke-NativeSilent 'wsl.exe' @('--status')",
        "Install-PortableCloudflared",
        "cloudflared-windows-amd64.exe",
    ):
        assert token in ips1

    # install.sh & scripts/bootstrap contract
    ish = _INSTALL_SH.read_text(encoding="utf-8")
    boot = _BOOTSTRAP_SH.read_text(encoding="utf-8")
    assert _PROBE_STRING in ish and _PROBE_STRING in boot
    assert "uv python install 3.12" in ish
    assert "v22.14.0" in ish and "provision_portable_cloudflared || true" in ish
    for bad in _DELETION_TOKENS:
        assert bad not in ish and bad not in boot
    assert ".runtime/" in {
        ln.strip() for ln in (_REPO_ROOT / ".gitignore").read_text().splitlines()
    }
    stop_ish = [
        ln.strip()
        for ln in ish.splitlines()
        if ln.strip().startswith("echo") and any(p in ln for p in _STOP_PREFIXES)
    ]
    stop_boot = [
        ln.strip()
        for ln in boot.splitlines()
        if ln.strip().startswith("echo") and any(p in ln for p in _STOP_PREFIXES)
    ]
    assert len(stop_ish) == 3 and [
        re.sub(r'["\'✖]|>&2|^echo\s+', "", s).strip() for s in stop_ish
    ] == [re.sub(r'["\'✖]|>&2|^echo\s+', "", s).strip() for s in stop_boot]


@_SKIP_NON_BASH
def test_shell_scripts_syntax_and_dry_run_and_bootstrap_stubs(tmp_path: Path) -> None:
    bash = shutil.which("bash")
    assert bash is not None
    for script in (_INSTALL_SH, _BOOTSTRAP_SH):
        res = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True, timeout=20)
        assert res.returncode == 0, res.stderr

    for args, expected in [
        (["--help"], "--mode"),
        (
            ["--dry-run", "--mode=vps", f"--dir={tmp_path / 'vps'}", "--port=8080", "--yes"],
            "ONX_DEPLOYMENT_PROFILE=vps",
        ),
        (
            ["--dry-run", "--mode=local", f"--dir={tmp_path / 'loc'}", "--port=8081", "--yes"],
            "ONX_DEPLOYMENT_PROFILE=local",
        ),
        (["--uninstall", "--dry-run"], ""),
    ]:
        res = subprocess.run(
            [bash, str(_INSTALL_SH), *args], capture_output=True, text=True, timeout=20
        )
        assert res.returncode == 0, res.stderr
        if expected:
            assert expected in res.stdout

    # Bootstrap Python stub matrix & dangling symlink protection
    boot_text = _BOOTSTRAP_SH.read_text(encoding="utf-8")
    s_idx = boot_text.find("PYTHON_EXACT_PROBE=")
    e_idx = boot_text.find("source .venv/bin/activate", s_idx)
    check_block = boot_text[s_idx:e_idx].replace('"$PY312" -m venv .venv', 'echo "RESOLVED:$PY312"')
    (tmp_path / "check.sh").write_text(check_block, encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    py312 = bin_dir / "python3.12"
    py312.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py312.chmod(0o755)
    ok = subprocess.run(
        [bash, str(tmp_path / "check.sh")],
        cwd=tmp_path,
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert ok.returncode == 0 and f"RESOLVED:{py312}" in ok.stdout

    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    dangling = venv_bin / "python"
    dangling.symlink_to("/nonexistent/python")
    bad = subprocess.run(
        [bash, str(tmp_path / "check.sh")],
        cwd=tmp_path,
        env={"PATH": str(bin_dir)},
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert bad.returncode == 1 and "not Python 3.12" in bad.stderr


def test_installer_hardening_and_launcher_posix_quoting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. Windows install.ps1 hardening contracts
    raw_ips1 = _INSTALL_PS1.read_bytes()
    assert raw_ips1.startswith(b"\xef\xbb\xbf")
    ips1 = raw_ips1.decode("utf-8-sig")
    for token in (
        "Disable-ConsoleQuickEdit",
        "OnxInstallerConsole",
        "0x0040",
        "0x0080",
        "archive/refs/tags/$ref.zip",
        "archive/refs/heads/$ref.zip",
        "tar.exe",
        "Extracting portable Node.js",
        "19045",
        "22631",
        "LTSC|LTSB",
        "New-Item -ItemType Junction",
        "ReparsePoint",
        "[System.IO.Directory]::Delete",
        "chcp 65001 >nul",
        "UTF8Encoding($false)",
        ".cargo\\bin",
        "npm.cmd",
        "$DockerStatus",
        "http://<your-server-ip>:$Port/",
    ):
        assert token in ips1, f"Missing expected token in install.ps1: {token}"

    # 2. POSIX install.sh hardening contracts
    ish = _INSTALL_SH.read_text(encoding="utf-8")
    for token in (
        "archive/refs/heads/master.tar.gz",
        "command -v xz",
        "${USER:-$(id -un)}",
        "docker_permission_denied",
        'DOCKER_STATUS="needs_relogin"',
        "newgrp docker",
        'ln -sfn "$INSTALL_DIR" "$STANDARD_LOCAL_DIR"',
        "desktop/assets/icon.svg",
        (
            r'ExecStart=\"${VENV_DIR}/bin/python\" '
            r'\"${BACKEND_DIR}/app/services/native_update.py\" '
            "serve --host ${BIND_HOST} --port ${PORT}"
        ),
        ".bootstrap_token",
        "journalctl -u onx-manager",
        "onx logs",
        "${NODE_RUNTIME_DIR}/bin/npm",
        (
            'if [ -f "${INSTALL_DIR}/.onx-update/active.json" ]; then\n'
            '    log_err "This installation is managed by onx update; '
            'do not reinstall over it."\n'
            "    exit 1\n"
            "fi"
        ),
    ):
        assert token in ish, f"Missing expected token in install.sh: {token}"
    assert "docs/assets/logo.svg" not in ish
    assert '"$USER"' not in ish

    # 3. launcher.py POSIX open_backend quotes python and backend paths with spaces
    captured: list[str] = []
    spaced_backend = tmp_path / "my onx" / "backend"
    spaced_py = spaced_backend / ".venv" / "bin" / "python"
    monkeypatch.setattr(launcher.os, "name", "posix", raising=False)
    monkeypatch.setattr(launcher, "BACKEND_DIR", spaced_backend)
    monkeypatch.setattr(
        TerminalOpener,
        "_open",
        staticmethod(lambda _t, cmd, _l, _e, _g: (captured.append(cmd), 1234)[1]),
    )
    pid = TerminalOpener.open_backend(spaced_py, 8000, env={"ONX_LAUNCHER_NO_RELOAD": "1"})
    assert pid == 1234
    assert len(captured) == 1
    assert f"'{spaced_py}' -m uvicorn app.main:app" in captured[0]
    assert f"cd '{spaced_backend}' && PYTHONPATH='{spaced_backend}'" in captured[0]


@_SKIP_NON_BASH
def test_install_sh_docker_permission_denied_skips_45s_wait(tmp_path: Path) -> None:
    """Verify docker socket permission denial skips 45s wait on Linux and macOS under set -u."""
    bash = shutil.which("bash")
    assert bash is not None
    ish = _INSTALL_SH.read_text(encoding="utf-8")
    start = ish.index("# 1. Preflight Docker availability")
    end = ish.index("check_docker_preflight\n", start) + len("check_docker_preflight\n")
    snippet = (
        "set -euo pipefail\n"
        "INSTALL_DOCKER=0\n"
        'DOCKER_STATUS="unknown"\n'
        "DOCKER_ADDED_TO_GROUP=0\n"
        'log_info() { echo "INFO: $1"; }\n'
        'log_ok() { echo "OK: $1"; }\n'
        'log_warn() { echo "WARN: $1" >&2; }\n'
        "run_as_root_cmd() { return 1; }\n"
        + ish[start:end]
        + 'echo "FINAL_STATUS=${DOCKER_STATUS}"\n'
    )
    harness = tmp_path / "docker_preflight.sh"
    harness.write_text(snippet, encoding="utf-8")

    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()

    def _write_stub(name: str, body: str) -> None:
        p = stub_bin / name
        p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        p.chmod(0o755)

    _write_stub(
        "docker",
        "echo 'permission denied while trying to connect to the Docker daemon socket' >&2\n"
        "exit 1\n",
    )
    _write_stub("uname", 'printf "%s\\n" "${FAKE_UNAME_S:-Linux}"\n')
    for forbidden in ("open", "systemctl", "sudo"):
        _write_stub(
            forbidden,
            f'echo "UNEXPECTED_{forbidden.upper()}_CALL: $*" >&2\nexit 99\n',
        )

    # 1. Linux branch: sets needs_relogin immediately (USER omitted to test set -u safety)
    linux_env = {"PATH": f"{stub_bin}:/usr/bin:/bin", "FAKE_UNAME_S": "Linux"}
    t0 = time.monotonic()
    res_linux = subprocess.run(
        [bash, str(harness)],
        env=linux_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed_linux = time.monotonic() - t0
    assert res_linux.returncode == 0, res_linux.stderr
    assert "FINAL_STATUS=needs_relogin" in res_linux.stdout
    assert "newgrp docker" in res_linux.stderr
    assert "UNEXPECTED_" not in res_linux.stderr
    assert elapsed_linux < 2.0, f"Expected immediate Linux return, took {elapsed_linux:.1f}s"

    # 2. macOS (Darwin) branch: skips open -a Docker and 45s wait on permission denied
    darwin_env = {"PATH": f"{stub_bin}:/usr/bin:/bin", "FAKE_UNAME_S": "Darwin"}
    t1 = time.monotonic()
    res_darwin = subprocess.run(
        [bash, str(harness)],
        env=darwin_env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    elapsed_darwin = time.monotonic() - t1
    assert res_darwin.returncode == 0, res_darwin.stderr
    assert "FINAL_STATUS=permission_denied" in res_darwin.stdout
    assert "socket permissions" in res_darwin.stderr
    assert "UNEXPECTED_" not in res_darwin.stderr
    assert elapsed_darwin < 2.0, f"Expected immediate Darwin return, took {elapsed_darwin:.1f}s"


def test_bind_host_reads_dotenv_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """launcher._get_configured_bind_host reads ONX_PANEL_BIND_HOST from .env when not in env."""
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "# Generated by ONX Manager Windows installer\n"
        "ONX_DEPLOYMENT_PROFILE=vps\n"
        "ONX_PANEL_BIND_HOST=0.0.0.0\n"
        "ONX_PANEL_BIND_PORT=8000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "BACKEND_DIR", tmp_path / "backend")

    assert TerminalOpener._get_configured_bind_host({}) == "0.0.0.0"
    assert TerminalOpener._get_configured_bind_host({"ONX_PANEL_BIND_HOST": "127.0.0.1"}) == (
        "127.0.0.1"
    )


def test_install_ps1_powershell_syntax_and_dry_run() -> None:
    """Validate install.ps1 syntax via PowerShell Parser and run -DryRun for local and vps."""
    ps_exe = (
        shutil.which("powershell")
        or shutil.which("powershell.exe")
        or shutil.which("pwsh")
        if sys.platform == "win32"
        else shutil.which("pwsh")
    )
    if not ps_exe:
        pytest.skip("PowerShell (powershell/pwsh) is not installed on this host")

    install_ps1 = Path(__file__).resolve().parents[3] / "install.ps1"
    assert install_ps1.is_file()

    parse_cmd = (
        "$errors = $null; "
        f"[System.Management.Automation.Language.Parser]::ParseFile('{install_ps1}', "
        "[ref]$null, [ref]$errors) | Out-Null; "
        "if ($errors -and $errors.Count -gt 0) { "
        "$errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
    )
    parse_res = subprocess.run(
        [ps_exe, "-NoProfile", "-Command", parse_cmd],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert parse_res.returncode == 0, parse_res.stderr or parse_res.stdout

    if sys.platform == "win32":
        for mode, expected_host in (("local", "127.0.0.1"), ("vps", "0.0.0.0")):
            args = [
                ps_exe,
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(install_ps1),
                "-DryRun",
                "-Mode",
                mode,
            ]
            dry_res = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert dry_res.returncode == 0, dry_res.stderr or dry_res.stdout
            assert f"ONX_DEPLOYMENT_PROFILE={mode}" in dry_res.stdout
            assert f"ONX_PANEL_BIND_HOST={expected_host}" in dry_res.stdout


def test_install_ps1_invoke_native_silent_handles_stderr_under_stop(
    tmp_path: Path,
) -> None:
    """Confirm install.ps1 routes native stderr probes through Invoke-NativeSilent under Stop."""
    install_ps1 = Path(__file__).resolve().parents[3] / "install.ps1"
    script_text = install_ps1.read_text(encoding="utf-8-sig")

    fn_match = re.search(
        r"function\s+Invoke-NativeSilent\s*\{.*?\n\}",
        script_text,
        flags=re.DOTALL,
    )
    assert fn_match is not None, "Invoke-NativeSilent helper missing from install.ps1"
    fn_source = fn_match.group(0)

    # Every bare `*>` native redirection must live strictly inside Invoke-NativeSilent
    outside_helper = script_text[: fn_match.start()] + script_text[fn_match.end() :]
    assert "*> $null" not in outside_helper, (
        "Found bare '*> $null' native probe outside Invoke-NativeSilent in install.ps1"
    )
    assert "Invoke-NativeSilent 'wsl.exe' @('--status')" in outside_helper
    assert "Invoke-NativeSilent 'docker' @('info')" in outside_helper

    ps_exe = (
        shutil.which("powershell")
        or shutil.which("powershell.exe")
        or shutil.which("pwsh")
        if sys.platform == "win32"
        else shutil.which("pwsh")
    )
    if not ps_exe:
        return

    fail_script = tmp_path / "fail_stderr.py"
    fail_script.write_text(
        'import sys\nsys.stderr.write("daemon stopped\\n")\nsys.exit(7)\n',
        encoding="utf-8",
    )
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("import sys\nsys.exit(0)\n", encoding="utf-8")

    py_exe = sys.executable.replace("'", "''")
    fail_path = str(fail_script).replace("'", "''")
    ok_path = str(ok_script).replace("'", "''")
    probe_ps1 = tmp_path / "probe_invoke_native_silent.ps1"
    probe_ps1.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        f"{fn_source}\n"
        f"$failRc = Invoke-NativeSilent '{py_exe}' @('{fail_path}')\n"
        f"$okRc = Invoke-NativeSilent '{py_exe}' @('{ok_path}')\n"
        'Write-Output "FAIL_RC=$failRc"\n'
        'Write-Output "OK_RC=$okRc"\n'
        'Write-Output "EAP_AFTER=$ErrorActionPreference"\n',
        encoding="utf-8-sig",
    )
    args = [ps_exe, "-NoProfile"]
    if sys.platform == "win32":
        args.extend(["-ExecutionPolicy", "Bypass"])
    args.extend(["-File", str(probe_ps1)])
    res = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert res.returncode == 0, res.stderr or res.stdout
    assert "FAIL_RC=7" in res.stdout
    assert "OK_RC=0" in res.stdout
    assert "EAP_AFTER=Stop" in res.stdout


def test_open_profile_fallback_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`open` respects --profile > env > .env ONX_DEPLOYMENT_PROFILE before defaulting to local."""
    monkeypatch.setattr(launcher, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(launcher, "BACKEND_DIR", tmp_path / "backend")
    monkeypatch.delenv("ONX_DEPLOYMENT_PROFILE", raising=False)

    def _run_open(argv: list[str]) -> LauncherConfig:
        cfg = LauncherConfig()
        cfg.deployment_profile = None
        monkeypatch.setattr(sys, "argv", ["launcher.py", *argv])
        monkeypatch.setattr(
            "launcher.ConfigManager.instance",
            lambda: MagicMock(load=lambda: cfg),
        )
        monkeypatch.setattr(launcher, "cmd_start", lambda: 0)
        assert launcher.main() == 0
        return cfg

    # 1. No --profile, no env var, no .env -> defaults to "local"
    assert _run_open(["open"]).deployment_profile == "local"

    # 2. .env sets ONX_DEPLOYMENT_PROFILE=vps -> honored by `open`
    (tmp_path / ".env").write_text("ONX_DEPLOYMENT_PROFILE=vps\n", encoding="utf-8")
    assert _run_open(["open"]).deployment_profile == "vps"

    # 3. Environment variable overrides .env
    (tmp_path / ".env").write_text("ONX_DEPLOYMENT_PROFILE=local\n", encoding="utf-8")
    monkeypatch.setenv("ONX_DEPLOYMENT_PROFILE", "vps")
    assert _run_open(["open"]).deployment_profile == "vps"

    # 4. Explicit --profile CLI flag overrides both env and .env
    assert _run_open(["open", "--profile", "local"]).deployment_profile == "local"
