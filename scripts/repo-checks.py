"""Shared check orchestration for CI and the shell/PowerShell adapters."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
SCRIPTS = ROOT / "scripts"
GATES = (
    "check-docs-sync",
    "check-route-contract",
    "check-db-revision",
    "check-version-propagation",
    "check-ruff-baseline",
    "check-ps1-bom",
    "check-stray-db",
)


def check_requirements() -> None:
    with (BACKEND / "pyproject.toml").open("rb") as manifest:
        project = tomllib.load(manifest)["project"]
    for filename, declared in (
        ("requirements.txt", project["dependencies"]),
        ("requirements-dev.txt", ["-r requirements.txt", *project["optional-dependencies"]["dev"]]),
    ):
        entries = [
            line for raw in (BACKEND / filename).read_text(encoding="utf-8").splitlines()
            if (line := raw.strip()) and not line.startswith("#")
        ]
        if sorted(entries) != sorted(declared):
            raise SystemExit(f"backend/{filename} must match backend/pyproject.toml")
    print("OK: runtime and development requirements match backend/pyproject.toml", flush=True)


def run(label: str, args: list[str], cwd: Path = ROOT) -> None:
    print(f"==> {label}", flush=True)
    subprocess.run(args, cwd=cwd, check=True)


def run_gate(name: str) -> None:
    run(name, [sys.executable, str(SCRIPTS / name)], BACKEND)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode", nargs="?", default="invariants", choices=("invariants", "backend", "reverify")
    )
    args = parser.parse_args()
    try:
        if args.mode == "backend":
            run_gate("check-ruff-baseline")
            run("backend typecheck", [sys.executable, "-m", "pyright"], BACKEND)
        else:
            check_requirements()
            for gate in GATES:
                run_gate(gate)
        if args.mode != "invariants":
            run("backend pytest", [sys.executable, "-m", "pytest", "-q", "--tb=short"], BACKEND)
        if args.mode == "reverify":
            npm = "npm.cmd" if sys.platform == "win32" else "npm"
            for action in ("typecheck", "lint", "test", "build"):
                run(f"frontend {action}", [npm, "run", action], ROOT / "frontend")
    except subprocess.CalledProcessError as exc:
        return exc.returncode if exc.returncode > 0 else 128 - exc.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
