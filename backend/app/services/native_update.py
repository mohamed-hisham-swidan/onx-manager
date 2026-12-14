"""Native installer update transaction. This file also runs from the stable bootstrap venv."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import sqlite3
import ssl
import stat
import subprocess
import sys
import time
import tomllib
from datetime import UTC
from pathlib import Path

ORIGIN = "https://github.com/mohamed-hisham-swidan/onx-manager.git"
TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
STATE = ".onx-update"
DB = "backend/data/onx.db"
FILES = (".env", "backend/config", "backend/data")


class UpdateError(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise UpdateError(message)


def version(tag):
    match = TAG.fullmatch(tag)
    require(match, "Select a stable vMAJOR.MINOR.PATCH release")
    return tuple(map(int, match.groups()))


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def sync_dir(path):
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def write_record(path, record):
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "nt":
            import ctypes

            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong)
            if not move(str(tmp), str(path), 0x1 | 0x8):  # replace existing, write through
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(tmp, path)
        sync_dir(path.parent)
    finally:
        tmp.unlink(missing_ok=True)


def read_record(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def state_dir(root):
    state = root / STATE
    require(
        not state.is_symlink() and not getattr(state, "is_junction", lambda: False)(),
        "Update state cannot be a link or junction",
    )
    if os.name != "nt" and state.is_dir():
        require(
            state.stat().st_uid == os.geteuid() and not state.stat().st_mode & 0o077,
            "Run updates as the native service account with private update state",
        )
    require((state / "native-v1").is_file(), "Not a native staged-update installation")
    return state


@contextlib.contextmanager
def lock(state):
    with (state / "maintenance.lock").open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise UpdateError(
                "Stop the panel and finish any other update before entering maintenance"
            ) from exc
        yield


def active(root):
    return read_record(state_dir(root) / "active.json", {})


def generation(root, pointer):
    if not pointer:
        return root, root / DB
    ident = pointer["id"]
    require(re.fullmatch(r"[a-f0-9]{32}", ident), "Invalid active release pointer")
    stage = state_dir(root) / ident
    checkout, db = stage / "release", stage / "onx.db"
    require(checkout.is_dir() and db.is_file(), "Active release is incomplete")
    return checkout, db


def git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")
    return env


def run(args, cwd, *, env=None, timeout=120, output=False):
    try:
        return subprocess.run(
            [str(arg) for arg in args],
            cwd=cwd,
            env=env,
            check=True,
            capture_output=output,
            text=True,
            timeout=timeout,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise UpdateError(f"{Path(args[0]).name} failed during staged update") from exc


def git(checkout, *args):
    return run(
        ["git", "-c", "core.hooksPath=" + os.devnull, *args], checkout, env=git_env(), output=True
    ).strip()


def release_identity(checkout):
    require(
        (checkout / ".git").is_dir(),
        "Archive, linked worktree and desktop installs cannot use native update",
    )
    require(
        git(checkout, "config", "--local", "--get", "remote.origin.url") == ORIGIN,
        "Foreign release origin",
    )
    porcelain = git(checkout, "status", "--porcelain", "-uno")
    require(not porcelain, "Tracked release source is dirty")
    # Ignored runtime paths are expected, but untracked source is not.
    untracked = git(checkout, "ls-files", "--others", "--exclude-standard", "-z").split("\0")
    require(
        not any(name and not name.startswith(STATE + "/") for name in untracked),
        "Untracked release source is dirty",
    )
    with (checkout / "backend/pyproject.toml").open("rb") as stream:
        tag = "v" + tomllib.load(stream)["project"]["version"]
    require(version(tag) >= (0, 1, 1), "Updates start at v0.1.1")
    head = git(checkout, "rev-parse", "HEAD")
    require(
        git(checkout, "rev-parse", "refs/tags/" + tag + "^{commit}") == head,
        "Release does not match its version tag",
    )
    return tag, head


def regular_tree(path):
    info = path.lstat()
    require(
        not path.is_symlink() and not getattr(path, "is_junction", lambda: False)(),
        "Links and junctions in update state are unsupported",
    )
    if stat.S_ISDIR(info.st_mode):
        yield path, None
        for child in sorted(path.iterdir()):
            yield from regular_tree(child)
    else:
        require(
            stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
            "Special files and hard links in update state are unsupported",
        )
        yield path, info.st_size


def inventory(root, *, target=None, metadata_only=False):
    manifest = {}
    for relative in FILES:
        for path, size in regular_tree(root / relative):
            name = path.relative_to(root).as_posix()
            if name in {DB, DB + "-wal", DB + "-shm", DB + "-journal"}:
                continue
            if size is None:
                if target is not None:
                    (target / name).mkdir(parents=True, exist_ok=True, mode=0o700)
                manifest[name] = None
                continue
            if target is not None:
                with path.open("rb") as src, (target / name).open("xb") as dest:
                    shutil.copyfileobj(src, dest)
                    dest.flush()
                    os.fsync(dest.fileno())
            manifest[name] = [size, None if metadata_only else digest(path)]
    return manifest


def db_open(path):
    return contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3))


def settings(root):
    # Only the stock native SQLite layout is supported. The launcher and systemd
    # may supply the same values through their environment.
    env = {}
    for line in (root / ".env").read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        require(sep and re.fullmatch(r"ONX_[A-Z0-9_]+", key), "Unsupported native .env syntax")
        env[key] = value
    env.update({k: v for k, v in os.environ.items() if k.startswith("ONX_")})
    return env


def check_layout(root):
    env = settings(root)
    require(
        not any(key.startswith("MCS_") for key in os.environ),
        "Legacy persistence overrides are unsupported",
    )
    require(
        not any(
            env.get("ONX_" + name)
            for name in (
                "HOST_DATA_DIR",
                "HOST_STATE_DIR",
                "HOST_STATE_HOST_DIR",
                "JWT_PRIVATE_KEY",
                "MASTER_KEK",
            )
        ),
        "External state or inline keys are unsupported for this update",
    )
    require(
        env.get("ONX_STORAGE_BACKEND", "local") == "local",
        "Only local native backup storage is supported",
    )
    expected_paths = {
        "SERVERS_DATA_DIR": "data/servers",
        "BACKUP_STORAGE_PATH": "data/backups",
        "IMPORT_STAGING_DIR": "data/staging",
        "JWT_PRIVATE_KEY_PATH": "config/jwt_private_key.pem",
        "BACKUP_ENCRYPTION_KEY_PATH": "config/backup_encryption_key.bin",
        "MASTER_KEK_FILE": "config/master_kek.key",
    }
    for name, relative in expected_paths.items():
        value = Path(env.get("ONX_" + name) or relative)
        require(
            (root / "backend" / value).resolve() == root / "backend" / relative,
            f"Unsupported {name} location",
        )
    url = env.get("ONX_DATABASE_URL", "sqlite+aiosqlite:///data/onx.db")
    prefix = "sqlite+aiosqlite:///"
    require(
        url.startswith(prefix) and (root / "backend" / url[len(prefix) :]).resolve() == root / DB,
        "Only the native SQLite database is supported",
    )
    return env


def admission(root, db):
    require(db.is_file() and not db.is_symlink(), "Native database is missing or linked")
    with db_open(db) as conn:
        for query in (
            "SELECT 1 FROM servers WHERE status NOT IN ('stopped','created') "
            "OR deployment_pid IS NOT NULL OR external_id IS NOT NULL "
            "OR location_type != 'local'",
            "SELECT 1 FROM server_runtimes WHERE stopped_at IS NULL",
            "SELECT 1 FROM server_lifecycle_leases "
            "WHERE owner_token IS NOT NULL AND expires_at > CURRENT_TIMESTAMP",
            "SELECT 1 FROM task_queue WHERE status IN (1,5)",
            "SELECT 1 FROM operations WHERE status IN ('PREPARING','RUNNING','CANCEL_REQUESTED')",
        ):
            require(
                not conn.execute(query).fetchone(),
                "Drain all games, lifecycle leases and active work before updating",
            )
        for (raw,) in conn.execute(
            "SELECT root_path FROM servers WHERE root_path IS NOT NULL AND root_path != ''"
        ):
            path = (root / "backend" / raw).resolve()
            require(
                path.is_relative_to(root / "backend/data/servers"),
                "A managed world uses an external location",
            )
        revisions = [row[0] for row in conn.execute("SELECT version_num FROM alembic_version")]
        require(len(revisions) == 1, "Expected exactly one incumbent schema revision")
        return revisions[0]


def check_host(root, db):
    # Persisted stopped state alone is not proof: detect surviving native and
    # labeled Docker workloads even if their recorded handles were already cleared.
    import psutil

    world_root = root / "backend/data/servers"
    for process in psutil.process_iter(["name"]):
        name = (process.info["name"] or "").lower()
        if not name.startswith(("java", "tmux")):
            continue
        try:
            cwd = Path(process.cwd()).resolve()
            owned = cwd.is_relative_to(world_root) or bool(
                {"ONX_MANAGED", "MCS_MANAGED"} & process.environ().keys()
            )
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied as exc:
            raise UpdateError("Could not prove native game processes are stopped") from exc
        require(not owned, "A native game process still owns world state")

    with db_open(db) as conn:
        docker_used = conn.execute(
            "SELECT 1 FROM servers WHERE provider = 'docker' UNION "
            "SELECT 1 FROM server_runtimes WHERE provider_type = 'docker'"
        ).fetchone()
    docker = shutil.which("docker")
    require(docker or not docker_used, "Docker is needed to prove managed runtimes have exited")
    if docker:
        for prefix in ("com.onx-manager", "com.mcsmanager", "com.mcs-manager"):
            running = run(
                [docker, "ps", "--filter", f"label={prefix}.server_id", "--quiet"],
                root,
                timeout=15,
                output=True,
            )
            require(not running.strip(), "A managed Docker workload is still active")


def preview(root, tag, checksum):
    root = root.resolve()
    require(SHA.fullmatch(checksum), "Enter the trusted release bundle SHA-256")
    pointer = active(root)
    checkout, db = generation(root, pointer)
    current, commit = release_identity(checkout)
    require(version(tag) > version(current), "Target must be newer than the active release")
    # In the running service, DATABASE_URL points at the active generation.
    if not os.environ.get("ONX_NATIVE_ROOT"):
        check_layout(root)
    revision = admission(root, db)
    manifest = inventory(root, metadata_only=True)
    content_bytes = sum(entry[0] for entry in manifest.values() if entry is not None)
    minimum = 3 * (content_bytes + db.stat().st_size)
    free = shutil.disk_usage(state_dir(root)).free
    require(free > minimum, "Insufficient free disk for verified rollback and staging")
    return {
        "tag": tag,
        "sha256": checksum,
        "current": current,
        "commit": commit,
        "revision": revision,
        "generation": pointer.get("id"),
        "minimum_bytes": minimum,
        "free_bytes": free,
    }


def authorize(root, tag, checksum):
    selection = preview(root, tag, checksum)
    token = secrets.token_hex(16)
    write_record(state_dir(root) / (token + ".plan"), selection)
    return {**selection, "authorization": token}


def python_at(checkout):
    return checkout / "backend/.venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def runtime_env(root, checkout, db, *, base=None):
    env = settings(root) if base is None else base.copy()
    env.update(
        PYTHONPATH=str(checkout / "backend"),
        ONX_DATABASE_URL="sqlite+aiosqlite:///" + db.as_posix(),
        ONX_STATIC_DIR=str(checkout / "frontend/dist"),
        ONX_NATIVE_ROOT=str(root),
    )
    return env


def serve(root, host, port, generation_id=None):
    state = state_dir(root)
    pointer = active(root)
    checkout, db = generation(root, pointer)
    current_id = pointer.get("id", "baseline")
    if generation_id is None:
        # Lock in the serving process itself, not in a parent that can die
        # independently. Refuse if activation won the race to start.
        command = [
            str(python_at(checkout)),
            "-P",
            str(Path(__file__).resolve()),
            "serve",
            "--host",
            host,
            "--port",
            str(port),
            "--generation",
            current_id,
        ]
        if os.name != "nt":
            os.execv(command[0], command)
        return subprocess.call(command)
    with lock(state):
        require(
            active(root).get("id", "baseline") == generation_id,
            "Active release changed; restart the panel",
        )
        os.chdir(root / "backend")
        os.environ.update(runtime_env(root, checkout, db))
        sys.path.insert(0, str(checkout / "backend"))
        import uvicorn

        uvicorn.run("app.main:app", host=host, port=port, loop="asyncio")
    return 0


def stop_process(proc):
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def backup_db(source, target):
    with db_open(source) as src, contextlib.closing(sqlite3.connect(target)) as dest:
        src.backup(dest)
        require(
            dest.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "SQLite rollback verification failed",
        )
    with target.open("r+b") as stream:
        os.fsync(stream.fileno())


def schema(path):
    with db_open(path) as conn:
        require(
            conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "SQLite integrity verification failed",
        )
        return conn.execute("SELECT version_num FROM alembic_version").fetchall()


def stage_release(root, stage, bundle, plan):
    require(digest(bundle) == plan["sha256"], "Release bundle checksum mismatch")
    checkout = stage / "release"
    git(stage, "clone", "--branch", plan["tag"], "--", str(bundle), str(checkout))
    require(digest(bundle) == plan["sha256"], "Bundle changed during staging")
    git(checkout, "remote", "set-url", "origin", ORIGIN)
    tag, _ = release_identity(checkout)
    require(tag == plan["tag"], "Bundle tag and packaged version disagree")
    portable = root / (".runtime/node" if os.name == "nt" else ".runtime/node/bin")
    build_env = {**os.environ, "PATH": str(portable) + os.pathsep + os.environ.get("PATH", "")}
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm", path=build_env["PATH"])
    node = shutil.which("node", path=build_env["PATH"])
    require(node and npm, "Update requires Node 20.19+ or 22.13+ and npm on PATH")
    native_node = run([node, "--version"], root, output=True).strip()
    major, minor, _ = version(native_node)
    require(
        (major == 20 and minor >= 19) or (major == 22 and minor >= 13),
        "Unsupported Node version",
    )
    run([sys.executable, "-m", "venv", checkout / "backend/.venv"], stage, timeout=180)
    py = python_at(checkout)
    run([py, "-m", "pip", "install", "-r", "requirements.txt"], checkout / "backend", timeout=900)
    run([npm, "ci"], checkout / "frontend", env=build_env, timeout=900)
    run([npm, "run", "build"], checkout / "frontend", env=build_env, timeout=900)
    require((checkout / "frontend/dist/index.html").is_file(), "Staged frontend is missing")
    return checkout


def smoke_worker(port):
    """Run the release's HTTP app and DB/key checks without taking game ownership."""
    from datetime import datetime, timedelta
    from ipaddress import ip_address
    from threading import Timer

    import uvicorn
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    from app.core.config import ConfigFactory
    from app.core.persistence.db import database
    from app.core.persistence.db_revision import check_database_compatibility
    from app.main import app
    from app.modules.auth.infrastructure.jwt import init_jwt_from_settings

    now = datetime.now(UTC)
    private_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ONX staged health")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(minutes=10))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False
        )
        .sign(private_key, hashes.SHA256())
    )
    cert = Path("../tls.crt")
    key = Path("../tls.key")
    key.write_bytes(
        private_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        settings = ConfigFactory.global_settings()
        database.init(settings)
        try:
            result = await check_database_compatibility()
            require(result.ok, result.message)
            init_jwt_from_settings(settings)
            yield
        finally:
            await database.close()

    app.router.lifespan_context = lifespan
    timer = Timer(60, lambda: os._exit(1))
    timer.daemon = True
    timer.start()
    try:
        uvicorn.run(app, host="127.0.0.1", port=port, ssl_certfile=str(cert), ssl_keyfile=str(key))
    finally:
        timer.cancel()


def smoke(root, checkout, snapshot, db, tag):
    import socket

    py = python_at(checkout)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    env = runtime_env(root, checkout, db, base={})
    for key_name, name in (
        ("JWT_PRIVATE_KEY_PATH", "jwt_private_key.pem"),
        ("BACKUP_ENCRYPTION_KEY_PATH", "backup_encryption_key.bin"),
        ("MASTER_KEK_FILE", "master_kek.key"),
    ):
        env["ONX_" + key_name] = str(snapshot / "backend/config" / name)
    env.update(
        ONX_SERVERS_DATA_DIR="data/servers",
        ONX_BACKUP_STORAGE_PATH="data/backups",
        ONX_IMPORT_STAGING_DIR="data/staging",
        ONX_STORAGE_BACKEND="local",
        ONX_PANEL_ORIGIN="",
        ONX_DEPLOYMENT_PROFILE="local",
        ONX_PANEL_BIND_HOST="127.0.0.1",
        ONX_PANEL_BIND_PORT=str(port),
    )
    env.pop("ONX_NATIVE_ROOT", None)
    deadline = time.monotonic() + 45
    with (snapshot / "smoke.log").open("wb") as log:
        proc = subprocess.Popen(
            [str(py), "-P", str(Path(__file__).resolve()), "smoke-worker", str(port)],
            cwd=snapshot / "backend",
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            cert = snapshot / "tls.crt"
            while proc.poll() is None and time.monotonic() < deadline:
                if not cert.is_file() or not cert.stat().st_size:
                    time.sleep(0.25)
                    continue
                context = ssl.create_default_context(cafile=str(cert))
                conn = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=2)
                try:
                    conn.request("GET", "/health")
                    response = conn.getresponse()
                    if response.status == 200:
                        health = json.loads(response.read())
                        require(
                            health.get("version") == tag[1:]
                            and health.get("database") == "connected",
                            "Staged health reported wrong build or database",
                        )
                        conn.request("GET", "/", headers={"Accept": "text/html"})
                        page = conn.getresponse()
                        require(page.status == 200, "Staged SPA route failed")
                        page.read()
                        return
                except (ConnectionRefusedError, TimeoutError, http.client.RemoteDisconnected):
                    time.sleep(0.25)
                finally:
                    conn.close()
            raise UpdateError("Staged TLS health failed; see private smoke log")
        finally:
            stop_process(proc)


def apply(root, token, bundle):
    require(re.fullmatch(r"[a-f0-9]{32}", token), "Invalid authorization")
    state = state_dir(root)
    with lock(state):
        plan = read_record(state / (token + ".plan"))
        require(plan, "Unknown authorization; run preview again")
        prior = active(root)
        if prior.get("id") == token:
            return prior
        fresh = preview(root, plan["tag"], plan["sha256"])
        require(
            all(plan[k] == fresh[k] for k in ("current", "commit", "revision", "generation")),
            "Active release or revision changed; run preview again",
        )
        require(
            bundle.is_file() and digest(bundle) == plan["sha256"],
            "Release bundle checksum mismatch",
        )
        require(
            fresh["free_bytes"] > fresh["minimum_bytes"] + 2 * bundle.stat().st_size,
            "Insufficient disk for artifact and rollback",
        )
        stage = state / token
        if stage.exists():
            # Only this uncommitted, opaque transaction directory is disposable.
            require(
                not (stage / "receipt.json").exists() or prior.get("id") != token,
                "Cannot replace an active stage",
            )
            shutil.rmtree(stage)
        stage.mkdir(mode=0o700)
        checkout = stage_release(root, stage, bundle, plan)
        _, source_db = generation(root, prior)
        check_host(root, source_db)
        snapshot = stage / "rollback"
        snapshot.mkdir(mode=0o700)
        before = inventory(root, target=snapshot)
        require(before == inventory(snapshot), "Config or world snapshot verification failed")
        rollback_db = snapshot / DB
        backup_db(source_db, rollback_db)
        candidate = stage / "onx.db"
        backup_db(rollback_db, candidate)
        env = runtime_env(root, checkout, candidate)
        # Alembic only sees the candidate database.
        run(
            [python_at(checkout), "-P", "-m", "alembic", "upgrade", "head"],
            checkout / "backend",
            env=env,
        )
        revisions = schema(candidate)
        require(len(revisions) == 1, "Staged schema has no single forward head")
        scratch = stage / "smoke"
        shutil.copytree(snapshot, scratch)
        scratch_db = scratch / DB
        scratch_db.unlink()
        backup_db(candidate, scratch_db)
        smoke(root, checkout, scratch, scratch_db, plan["tag"])
        require(before == inventory(root), "Config or world bytes changed during maintenance")
        require(
            admission(root, source_db) == plan["revision"],
            "Incumbent revision changed during maintenance",
        )
        fresh_db = stage / "compare.db"
        backup_db(source_db, fresh_db)
        require(digest(fresh_db) == digest(rollback_db), "Incumbent DB changed during maintenance")
        fresh_db.unlink()
        receipt = {
            "id": token,
            "tag": plan["tag"],
            "sha256": plan["sha256"],
            "previous": prior.get("id"),
            "revision": revisions[0][0],
            "previous_revision": plan["revision"],
            "committed_at": int(time.time()),
        }
        write_record(
            stage / "guard.json",
            {
                "files": before,
                "db": digest(candidate),
                "previous_db": digest(source_db),
                "rollback_db": digest(rollback_db),
                "previous": prior,
            },
        )
        write_record(stage / "receipt.json", receipt)
        write_record(state / "active.json", receipt)
        return receipt


def rollback(root):
    state = state_dir(root)
    with lock(state):
        pointer = active(root)
        if not pointer:
            return pointer
        stage = state / pointer["id"]
        guard = read_record(stage / "guard.json")
        _, db = generation(root, pointer)
        _, previous_db = generation(root, guard["previous"])
        require(
            not any(Path(str(db) + suffix).exists() for suffix in ("-wal", "-journal"))
            and digest(db) == guard["db"],
            "Active DB has changed; refusing to discard later data",
        )
        require(
            digest(previous_db) == guard["previous_db"],
            "Previous DB changed; refusing unsafe rollback",
        )
        require(
            digest(stage / "rollback" / DB) == guard["rollback_db"],
            "Rollback DB verification failed",
        )
        require(
            json.loads(json.dumps(inventory(root))) == guard["files"],
            "Config or world bytes changed; refusing to discard later data",
        )
        require(
            json.loads(json.dumps(inventory(stage / "rollback"))) == guard["files"],
            "Rollback config or world verification failed",
        )
        write_record(state / "active.json", guard["previous"])
        return guard["previous"]


def main():
    parser = argparse.ArgumentParser(prog="onx update")
    commands = parser.add_subparsers(dest="command", required=True)
    select = commands.add_parser("preview")
    select.add_argument("tag")
    select.add_argument("sha256")
    execute = commands.add_parser("apply")
    execute.add_argument("authorization")
    execute.add_argument("bundle", type=Path)
    commands.add_parser("status")
    commands.add_parser("rollback")
    listener = commands.add_parser("serve")
    listener.add_argument("--host", required=True)
    listener.add_argument("--port", required=True, type=int)
    listener.add_argument("--generation", default=None)
    worker = commands.add_parser("smoke-worker")
    worker.add_argument("port", type=int)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[3]
    try:
        if args.command == "smoke-worker":
            smoke_worker(args.port)
            return 0
        if args.command == "serve":
            return serve(root, args.host, args.port, generation_id=args.generation)
        if args.command == "status":
            result = active(root)
        elif args.command == "preview":
            result = authorize(root, args.tag, args.sha256)
        elif args.command == "apply":
            result = apply(root, args.authorization, args.bundle.resolve())
        else:
            result = rollback(root)
        print(json.dumps(result, indent=2))
        return 0
    except (UpdateError, OSError, sqlite3.Error) as exc:
        print(f"Update refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
