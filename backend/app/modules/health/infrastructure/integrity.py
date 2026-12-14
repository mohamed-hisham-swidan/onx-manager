from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from app.core.config import AppSettings
from app.core.identity import IDENTITY
from app.modules.health.domain.services import IntegrityChecker
from app.modules.health.domain.value_objects import IntegrityCheck, IntegrityReport
from app.modules.server.application.services.jar_service import resolve_server_dir

logger = logging.getLogger(f"{IDENTITY.logger_prefix_new}.health.integrity")


def _default_data_dir() -> Path:
    return Path(AppSettings().servers_data_dir)


def _resolve_path(server_id: str, root_path: str | None = None) -> Path | None:
    if root_path:
        p = Path(root_path)
        if p.is_dir():
            return p
    raw = resolve_server_dir(server_id)
    if raw:
        p = Path(raw)
        if p.exists():
            return p
    short_id = server_id[:8]
    if short_id:
        data_dir = _default_data_dir()
        for candidate in data_dir.glob(f"*-{short_id}"):
            if candidate.is_dir():
                return candidate
    return None


def _check_filesystem_sync(
    server_id: str,
    scope: str = "full",
    root_path: str | None = None,
) -> IntegrityReport:
    checks: list[IntegrityCheck] = []
    srvd = _resolve_path(server_id, root_path)

    if srvd is None:
        checks.append(
            IntegrityCheck(
                check_name="server_directory",
                severity="critical",
                status="error",
                detail=f"Server directory not found for {server_id}",
            )
        )
        return IntegrityReport(server_id=server_id, checks=checks, overall_status="fail")

    checks.append(
        IntegrityCheck(
            check_name="server_directory",
            severity="critical",
            status="pass",
            detail=str(srvd),
        )
    )

    _check_jar(srvd, checks)
    _check_properties(srvd, checks)
    _check_eula(srvd, checks)
    _check_world(srvd, checks)

    if scope == "full":
        _check_disk_space(srvd, checks)

    overall = _compute_overall(checks)
    return IntegrityReport(
        server_id=server_id,
        checks=checks,
        overall_status=overall,
        scope=scope,
    )


class FilesystemIntegrityChecker(IntegrityChecker):
    async def check(
        self,
        server_id: str,
        scope: str = "full",
        root_path: str | None = None,
    ) -> IntegrityReport:
        return await asyncio.to_thread(_check_filesystem_sync, server_id, scope, root_path)


def _check_jar(srvd: Path, checks: list[IntegrityCheck]) -> None:
    jar_files = list(srvd.glob("*.jar"))
    if not jar_files:
        _check_modern_forge_layout(srvd, checks)
        return
    server_jars = [f for f in jar_files if "server" in f.name.lower()]
    if server_jars:
        checks.append(
            IntegrityCheck(
                check_name="server_jar",
                severity="critical",
                status="pass",
                detail=f"Found server jar: {server_jars[0].name}",
            )
        )
    else:
        checks.append(
            IntegrityCheck(
                check_name="server_jar",
                severity="warning",
                status="warn",
                detail=(
                    f"Found jar(s): {', '.join(f.name for f in jar_files[:3])} "
                    "— none named 'server'"
                ),
            )
        )


def _find_modern_argfile(srvd: Path) -> Path | None:
    for pattern in (
        "libraries/net/neoforged/neoforge/*/unix_args.txt",
        "libraries/net/neoforged/neoforge/*/win_args.txt",
        "libraries/net/minecraftforge/forge/*/unix_args.txt",
        "libraries/net/minecraftforge/forge/*/win_args.txt",
        "libraries/org/quiltmc/quilt-loader/*/unix_args.txt",
    ):
        matches = sorted(srvd.glob(pattern))
        if matches and matches[0].is_file():
            return matches[0]
    return None


def _check_modern_forge_layout(srvd: Path, checks: list[IntegrityCheck]) -> None:
    """Forge/NeoForge >= 1.17 installers produce ``libraries/.../unix_args.txt``
    (and optionally ``run.sh``/``run.bat``) with no top-level server jar.
    """
    run_sh = srvd / "run.sh"
    run_bat = srvd / "run.bat"
    libraries = srvd / "libraries"
    argfile = _find_modern_argfile(srvd)
    if argfile is not None:
        rel = argfile.relative_to(srvd).as_posix()
        checks.append(
            IntegrityCheck(
                check_name="server_jar",
                severity="critical",
                status="pass",
                detail=f"Modern argfile install detected: {rel}",
            )
        )
    elif (run_sh.is_file() or run_bat.is_file()) and libraries.is_dir():
        script_name = "run.sh" if run_sh.is_file() else "run.bat"
        checks.append(
            IntegrityCheck(
                check_name="server_jar",
                severity="critical",
                status="pass",
                detail=(
                    f"Forge-style install detected: {script_name} + libraries/ (no top-level jar)"
                ),
            )
        )
    else:
        checks.append(
            IntegrityCheck(
                check_name="server_jar",
                severity="critical",
                status="fail",
                detail=(
                    "No .jar files, argfile (libraries/.../unix_args.txt), or run script "
                    "(run.sh/run.bat) + libraries/ layout found in server directory"
                ),
            )
        )


def _check_properties(srvd: Path, checks: list[IntegrityCheck]) -> None:
    props_path = srvd / "server.properties"
    if not props_path.is_file():
        checks.append(
            IntegrityCheck(
                check_name="server_properties",
                severity="critical",
                status="fail",
                detail="server.properties not found",
            )
        )
        return

    try:
        content = props_path.read_text(encoding="utf-8", errors="replace")
        required_keys = ["server-port", "level-name", "gamemode"]
        missing = [k for k in required_keys if f"{k}=" not in content]
        if missing:
            checks.append(
                IntegrityCheck(
                    check_name="server_properties",
                    severity="warning",
                    status="warn",
                    detail=f"Missing keys: {', '.join(missing)}",
                )
            )
        else:
            checks.append(
                IntegrityCheck(
                    check_name="server_properties",
                    severity="critical",
                    status="pass",
                )
            )
    except (FileNotFoundError, PermissionError) as exc:
        checks.append(
            IntegrityCheck(
                check_name="server_properties",
                severity="critical",
                status="error",
                detail=str(exc),
            )
        )


def _check_eula(srvd: Path, checks: list[IntegrityCheck]) -> None:
    eula_path = srvd / "eula.txt"
    if not eula_path.is_file():
        checks.append(
            IntegrityCheck(
                check_name="eula",
                severity="warning",
                status="warn",
                detail="eula.txt not found — server may prompt on first start",
            )
        )
        return
    try:
        content = eula_path.read_text(encoding="utf-8", errors="replace")
        if "eula=true" in content:
            checks.append(
                IntegrityCheck(
                    check_name="eula",
                    severity="warning",
                    status="pass",
                    detail="EULA accepted",
                )
            )
        else:
            checks.append(
                IntegrityCheck(
                    check_name="eula",
                    severity="warning",
                    status="warn",
                    detail="EULA not accepted (eula=false or not set)",
                )
            )
    except (FileNotFoundError, PermissionError) as exc:
        checks.append(
            IntegrityCheck(
                check_name="eula",
                severity="warning",
                status="error",
                detail=str(exc),
            )
        )


def _check_world(srvd: Path, checks: list[IntegrityCheck]) -> None:
    props_path = srvd / "server.properties"
    level_name = "world"
    if props_path.is_file():
        try:
            for line in props_path.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.strip().startswith("level-name="):
                    level_name = line.strip().split("=", 1)[1].strip()
                    break
        except (FileNotFoundError, PermissionError):
            pass

    world_dir = srvd / level_name
    if world_dir.is_dir():
        level_dat = world_dir / "level.dat"
        if level_dat.is_file():
            checks.append(
                IntegrityCheck(
                    check_name="world_data",
                    severity="warning",
                    status="pass",
                    detail=f"World '{level_name}' found with level.dat",
                )
            )
        else:
            checks.append(
                IntegrityCheck(
                    check_name="world_data",
                    severity="warning",
                    status="warn",
                    detail=f"World directory '{level_name}' exists but missing level.dat",
                )
            )
    else:
        checks.append(
            IntegrityCheck(
                check_name="world_data",
                severity="info",
                status="pass",
                detail="No world directory yet (first start pending)",
            )
        )


def _check_disk_space(srvd: Path, checks: list[IntegrityCheck]) -> None:
    try:
        import shutil

        usage = shutil.disk_usage(str(srvd))
        free_gb = usage.free / (1024**3)
        if free_gb < 1:
            checks.append(
                IntegrityCheck(
                    check_name="disk_space",
                    severity="critical",
                    status="fail",
                    detail=f"Only {free_gb:.1f} GB free on {srvd.anchor}",
                )
            )
        elif free_gb < 5:
            checks.append(
                IntegrityCheck(
                    check_name="disk_space",
                    severity="warning",
                    status="warn",
                    detail=f"Low disk space: {free_gb:.1f} GB free on {srvd.anchor}",
                )
            )
        else:
            checks.append(
                IntegrityCheck(
                    check_name="disk_space",
                    severity="info",
                    status="pass",
                    detail=f"{free_gb:.1f} GB free on disk",
                )
            )
    except (FileNotFoundError, PermissionError, OSError) as exc:
        checks.append(
            IntegrityCheck(
                check_name="disk_space",
                severity="warning",
                status="error",
                detail=str(exc),
            )
        )


def _compute_overall(checks: list[IntegrityCheck]) -> str:
    for c in checks:
        if c.severity == "critical" and c.status in ("fail", "error"):
            return "fail"
    for c in checks:
        if c.status in ("warn", "error"):
            return "warn"
    return "pass"
