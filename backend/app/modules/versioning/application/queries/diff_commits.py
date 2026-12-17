from __future__ import annotations

import re
from typing import Any

from app.core.exceptions import (
    CaseCollisionError,
    LockfileFormatError,
    LockfileInvalidError,
    NotFoundError,
)
from app.core.query_bus import Query, QueryHandler
from app.modules.server.domain.repository import ServerRepository
from app.modules.versioning.application.git_branch_adapter import git_branch_context
from app.modules.versioning.domain.diff import (
    diff_commits,
    disables_online_mode,
    environment_summary,
    runtime_identity,
)
from app.modules.versioning.domain.lockfile import parse_lockfile
from app.modules.versioning.domain.repository import VersioningRepository

# Version readers need not have file or secret access. Never return arbitrary
# patches, comment text, free-form values, or unknown plugin settings.
_PUBLIC_PROPERTY = re.compile(
    r"[+-](?:(?:view-distance|simulation-distance|max-players|spawn-protection|server-port)="
    r"[0-9]{1,5}|(?:white-list|pvp|online-mode|enable-command-block|hardcore)=(?:true|false)"
    r"|difficulty=(?:peaceful|easy|normal|hard)|gamemode=(?:survival|creative|adventure|spectator))"
)


def _property_changes(patch: str) -> list[str]:
    return [line for line in patch.splitlines() if _PUBLIC_PROPERTY.fullmatch(line)][:40]


class DiffCommitsQuery(Query):
    server_id: str
    from_commit_id: str
    to_commit_id: str


class DiffCommitsHandler(QueryHandler[DiffCommitsQuery]):
    def __init__(
        self,
        server_repo: ServerRepository | None = None,
        versioning_repo: VersioningRepository | None = None,
    ) -> None:
        self._server_repo = server_repo
        self._versioning_repo = versioning_repo

    async def handle(self, query: DiffCommitsQuery) -> dict[str, Any]:
        from app.core.persistence.db import database
        from app.modules.server.infrastructure.repository import SQLServerRepository
        from app.modules.versioning.infrastructure.repository import SQLVersioningRepository

        if self._server_repo is not None and self._versioning_repo is not None:
            return await self._execute(query, self._server_repo, self._versioning_repo)

        async with database.session_factory() as session:
            server_repo = SQLServerRepository(session)
            versioning_repo = SQLVersioningRepository(session)
            return await self._execute(query, server_repo, versioning_repo)

    async def _execute(
        self,
        query: DiffCommitsQuery,
        server_repo: ServerRepository,
        versioning_repo: VersioningRepository,
    ) -> dict[str, Any]:
        from app.modules.shared.value_objects import ServerId

        try:
            server = await server_repo.get(ServerId(query.server_id))
        except Exception as exc:
            raise NotFoundError(f"Server '{query.server_id}' not found") from exc

        git_context = git_branch_context(server) if server is not None else None
        if git_context is not None:
            runner = git_context.service.open_runner(str(server.id), git_context.server_root)
            from_sha = runner.run(
                "rev-parse",
                "--verify",
                "--quiet",
                f"{query.from_commit_id}^{{commit}}",
                check=False,
            )
            to_sha = runner.run(
                "rev-parse", "--verify", "--quiet", f"{query.to_commit_id}^{{commit}}", check=False
            )
            if from_sha.returncode == 0 and to_sha.returncode == 0:
                from_resolved = from_sha.stdout.strip()
                to_resolved = to_sha.stdout.strip()

                def _lockfile(sha):
                    r = runner.run("show", f"{sha}:onx-jars.lock.json", check=False)
                    if r.returncode != 0:
                        return None
                    try:
                        return parse_lockfile(r.stdout.encode())
                    except (CaseCollisionError, LockfileFormatError, LockfileInvalidError):
                        return None

                lf_from = _lockfile(from_resolved)
                lf_to = _lockfile(to_resolved)

                mc_from = lf_from.mc if lf_from else None
                mc_to = lf_to.mc if lf_to else None
                loader_from = lf_from.loader.id if lf_from else None
                loader_to = lf_to.loader.id if lf_to else None
                loader_ver_from = lf_from.loader.version if lf_from else None
                loader_ver_to = lf_to.loader.version if lf_to else None
                lec_from = lf_from.lec.key if lf_from and lf_from.lec else None
                lec_to = lf_to.lec.key if lf_to and lf_to.lec else None
                files_from = {f.path: f.sha256 for f in lf_from.files} if lf_from else {}
                files_to = {f.path: f.sha256 for f in lf_to.files} if lf_to else {}
                added_mods = sorted(set(files_to) - set(files_from))
                removed_mods = sorted(set(files_from) - set(files_to))
                modified_mods = sorted(
                    p
                    for p in (set(files_from) & set(files_to))
                    if files_from[p] != files_to[p]
                )

                diff_result = runner.run(
                    "diff-tree",
                    "-r",
                    "--no-commit-id",
                    "--name-status",
                    "-z",
                    from_resolved,
                    to_resolved,
                    check=False,
                )
                added: list[str] = []
                removed: list[str] = []
                modified: list[str] = []
                tokens = diff_result.stdout.split("\x00")
                i = 0
                while i < len(tokens):
                    tok = tokens[i]
                    if not tok:
                        i += 1
                        continue
                    if "\t" in tok:
                        status, path = tok.split("\t", 1)
                        if status.startswith("A"):
                            added.append(path)
                        elif status.startswith("D"):
                            removed.append(path)
                        elif status.startswith("M"):
                            modified.append(path)
                        i += 1
                        continue
                    status = tok
                    if status[:1] in ("R", "C"):
                        old_path = tokens[i + 1] if i + 1 < len(tokens) else ""
                        new_path = tokens[i + 2] if i + 2 < len(tokens) else ""
                        if old_path:
                            removed.append(old_path)
                        if new_path:
                            added.append(new_path)
                        i += 3
                        continue
                    path = tokens[i + 1] if i + 1 < len(tokens) else ""
                    if path:
                        if status.startswith("A"):
                            added.append(path)
                        elif status.startswith("D"):
                            removed.append(path)
                        elif status.startswith("M"):
                            modified.append(path)
                    i += 2

                # Include change size, never config contents (which can contain secrets).
                line_changes: dict[str, dict[str, int]] = {}
                if added or modified or removed:
                    stats = runner.run(
                        "diff-tree", "-r", "--no-commit-id", "--no-renames", "--numstat", "-z",
                        from_resolved, to_resolved, check=False,
                    )
                    for item in stats.stdout.split("\x00"):
                        fields = item.split("\t", 2)
                        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
                            line_changes[fields[2]] = {
                                "added": int(fields[0]), "removed": int(fields[1]),
                            }

                property_changes: list[str] = []
                if "server.properties" in line_changes:
                    patch = runner.run(
                        "diff", "--no-ext-diff", "--no-textconv", "--unified=0",
                        from_resolved, to_resolved, "--", "server.properties", check=False,
                    )
                    if patch.returncode == 0:
                        property_changes = _property_changes(patch.stdout)

                def _is_core_jar(path: str) -> bool:
                    return "/" not in path and path.lower().endswith(".jar")

                lockfile_changed_paths = added_mods + removed_mods + modified_mods
                core_jar_changed = any(_is_core_jar(p) for p in lockfile_changed_paths)
                plugins_mods_changed = sum(
                    1 for p in lockfile_changed_paths if not _is_core_jar(p)
                )

                loader_changed = (loader_from or "") != (loader_to or "")
                loader_version_changed = (loader_ver_from or "") != (loader_ver_to or "")
                lec_changed = (lec_from or "") != (lec_to or "")
                version_changed = bool(
                    (mc_from or "") != (mc_to or "")
                    or loader_changed
                    or loader_version_changed
                    or lec_changed
                    or core_jar_changed
                )

                def _version_label(mc: str | None, loader_id: str | None) -> str | None:
                    parts = [
                        (loader_id or "").strip().capitalize(),
                        (mc or "").strip(),
                    ]
                    label = " ".join(p for p in parts if p)
                    return label or None

                source_version = _version_label(mc_from, loader_from)
                target_version = _version_label(mc_to, loader_to)

                all_git_paths = added + removed + modified
                config_files_changed = sum(
                    1 for p in all_git_paths if p != "onx-jars.lock.json"
                )
                settings_paths = {
                    "server.properties",
                    "config/onx-runtime.json",
                    "server-icon.png",
                }
                settings_changed_count = sum(
                    1 for p in all_git_paths if p in settings_paths
                )
                settings_changed = settings_changed_count > 0

                commits_ahead = 0
                ahead_res = runner.run(
                    "rev-list",
                    "--count",
                    f"{from_resolved}..{to_resolved}",
                    check=False,
                )
                if ahead_res.returncode == 0:
                    try:
                        commits_ahead = int(ahead_res.stdout.strip())
                    except (TypeError, ValueError):
                        commits_ahead = 0

                server_type_diff = (
                    {"from": loader_from or "", "to": loader_to or ""} if loader_changed else None
                )
                loader_version_diff = (
                    {"from": loader_ver_from or "", "to": loader_ver_to or ""}
                    if loader_version_changed
                    else None
                )
                mc_version_diff = (
                    {"from": mc_from or "", "to": mc_to or ""}
                    if (mc_from or "") != (mc_to or "")
                    else None
                )
                warning = False
                if "server.properties" in line_changes:
                    def properties(sha: str) -> str:
                        result = runner.run("show", f"{sha}:server.properties", check=False)
                        return result.stdout if result.returncode == 0 else ""

                    warning = disables_online_mode(
                        properties(from_resolved), properties(to_resolved)
                    )
                setup: dict[str, Any] = {"online_mode_disabled_warning": warning}
                if lf_from and lf_to:
                    setup.update(
                        requires_environment_choice=(
                            runtime_identity(lf_from) != runtime_identity(lf_to)
                        ),
                        target_summary=environment_summary(
                            query.from_commit_id, from_resolved, lf_from, lf_to
                        ),
                        source_summary=environment_summary(
                            query.to_commit_id, to_resolved, lf_to, lf_from
                        ),
                    )
                return {
                    **setup,
                    "from_commit_id": query.from_commit_id,
                    "to_commit_id": query.to_commit_id,
                    "has_changes": bool(
                        all_git_paths
                        or lockfile_changed_paths
                        or version_changed
                        or settings_changed
                        or commits_ahead > 0
                    ),
                    "server_type": server_type_diff,
                    "loader_version": loader_version_diff,
                    "minecraft_version": mc_version_diff,
                    "java_args": {},
                    "configs": {
                        "added": added, "removed": removed, "modified": modified,
                        "line_changes": line_changes,
                        "property_changes": property_changes,
                    },
                    "env_vars": {},
                    "mods": {
                        "added": added_mods,
                        "removed": removed_mods,
                        "modified": modified_mods,
                    },
                    "version_changed": version_changed,
                    "loader_changed": loader_changed,
                    "core_jar_changed": core_jar_changed,
                    "source_version": source_version,
                    "target_version": target_version,
                    "runtime_changes": (
                        f"{source_version} → {target_version}"
                        if version_changed and source_version and target_version
                        else None
                    ),
                    "plugins_mods_changed": plugins_mods_changed,
                    "config_files_changed": config_files_changed,
                    "settings_changed": settings_changed,
                    "settings_changed_count": settings_changed_count,
                    "commits_ahead": commits_ahead,
                }

        commit_a = await versioning_repo.get_commit(query.from_commit_id)
        if commit_a is None or commit_a.server_id != query.server_id:
            raise NotFoundError(
                f"From commit '{query.from_commit_id}' not found on server '{query.server_id}'"
            )

        commit_b = await versioning_repo.get_commit(query.to_commit_id)
        if commit_b is None or commit_b.server_id != query.server_id:
            raise NotFoundError(
                f"To commit '{query.to_commit_id}' not found on server '{query.server_id}'"
            )

        diff = diff_commits(commit_a, commit_b)
        return diff.to_dict()
