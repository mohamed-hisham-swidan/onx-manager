from __future__ import annotations

import os
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.core.allowlist import classify, validate_canonical_relpath
from app.core.exceptions import (
    ConflictError,
    DirtyWorktreeError,
    GitCommandError,
    GitTimeoutError,
    MergeConflictError,
    NotFoundError,
    OversizedGitTrackedFileError,
)
from app.core.host_state import HostStateLayout
from app.modules.versioning.domain.diff import (
    disables_online_mode,
    environment_summary,
    runtime_identity,
)
from app.modules.versioning.domain.lockfile import parse_lockfile
from app.modules.versioning.infrastructure.git_branches import GitBranchService
from app.modules.versioning.infrastructure.git_repository import (
    MAX_GIT_TRACKED_FILE_BYTES,
    PANEL_GITATTRIBUTES_CONTENT,
    scrub_gitattributes,
)
from app.modules.versioning.infrastructure.git_runner import GitRunner
from app.modules.versioning.infrastructure.git_save_commit import (
    _assert_no_case_collisions,
    _find_conflict_markers,
)
from app.modules.versioning.infrastructure.merge_engine import (
    SET_MERGEABLE_ARRAY_KEYS,
    merge_class_b_file,
    merge_lockfile_bytes,
)
from app.modules.versioning.infrastructure.secret_scanner import (
    assert_no_secrets,
    redact_conflict_value,
)

BINARY_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".jar",
        ".png",
        ".jpeg",
        ".jpg",
        ".gif",
        ".ico",
        ".zip",
        ".bin",
        ".ogg",
        ".webp",
        ".ttf",
        ".otf",
        ".nbt",
        ".schem",
        ".schematic",
        ".litematic",
        ".class",
        ".war",
        ".so",
        ".dll",
        ".dylib",
        ".gz",
        ".tar",
        ".mca",
        ".mcr",
        ".mp3",
        ".wav",
    }
)


def _is_binary_path(relpath: str, cls: str) -> bool:
    if cls == "A-JAR":
        return True
    lowered = relpath.lower()
    ext = "." + lowered.rsplit(".", 1)[-1] if "." in lowered.rsplit("/", 1)[-1] else ""
    return ext in BINARY_EXTENSIONS


def _contains_nul(*blobs: bytes | None) -> bool:
    return any(blob is not None and b"\x00" in blob for blob in blobs)


@dataclass(frozen=True)
class GitMergeResult:
    commit_id: str
    target_branch_name: str
    parent_commit_ids: tuple[str, str]
    base_commit_id: str | None
    changed_files: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    target_worktree: Path | None = None


class GitMergeService:
    def __init__(
        self, layout: HostStateLayout, *, git_executable: str = "git", timeout: float = 60.0
    ) -> None:
        self._layout = layout
        self._git_executable = git_executable
        self._timeout = timeout

    def _open_runner(self, server_id: str) -> GitRunner:
        segment = server_id
        repo_dir = self._layout.repo_dir(segment)
        repo_git = repo_dir / "repo.git"
        config_path = repo_dir / "gitconfig"
        return GitRunner(
            repo_path=repo_git,
            config_path=config_path,
            git_executable=self._git_executable,
            timeout=self._timeout,
        )

    def _run_git(
        self,
        args: list[str],
        *,
        cwd: str | Path,
        env: dict[str, str] | None,
        input_bytes: bytes | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess:
        """Run a Git subcommand with the service timeout and translate timeouts."""
        try:
            return subprocess.run(
                [args[0], *GitRunner._override_args(), *args[1:]],
                cwd=str(cwd),
                env=env,
                input=input_bytes,
                capture_output=True,
                timeout=self._timeout,
                check=check,
            )
        except FileNotFoundError as exc:
            from app.core.exceptions import GitUnavailableError
            from app.modules.versioning.infrastructure.git_runner import (
                GIT_NOT_INSTALLED_MESSAGE,
            )

            raise GitUnavailableError(
                GIT_NOT_INSTALLED_MESSAGE,
                details={"executable": str(self._git_executable)[:128]},
            ) from exc
        except subprocess.TimeoutExpired as exc:
            stderr = exc.stderr
            if isinstance(stderr, bytes):
                stderr_text = stderr.decode("utf-8", "replace")
            else:
                stderr_text = stderr or ""
            raise GitTimeoutError(
                f"Git command timed out after {self._timeout:g}s",
                command=" ".join(args[:2]),
                timeout_seconds=self._timeout,
                stderr=stderr_text,
            ) from exc

    def resolve_commit_ref(self, server_id: str, ref: str) -> str | None:
        runner = self._open_runner(server_id)
        for candidate in (f"refs/heads/{ref}", ref):
            r = runner.run(
                "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}", check=False
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip()
        return None

    def commit_parents(self, server_id: str, sha: str) -> tuple[str, ...]:
        runner = self._open_runner(server_id)
        r = runner.run("cat-file", "-p", sha, check=False)
        if r.returncode != 0:
            return ()
        parents = []
        for line in r.stdout.splitlines():
            if line.startswith("parent "):
                parents.append(line[len("parent "):].strip())
            elif not line:
                break
        return tuple(parents)

    def existing_merge_result(
        self, server_id: str, target_branch_name: str, ours_sha: str, theirs_sha: str
    ) -> GitMergeResult | None:
        runner = self._open_runner(server_id)
        head = self.resolve_commit_ref(server_id, f"refs/heads/{target_branch_name}")
        if head is None or head == ours_sha:
            return None
        if self.commit_parents(server_id, head) != (ours_sha, theirs_sha):
            return None
        diff = runner.run("diff", "--name-only", ours_sha, head, check=False)
        changed = (
            tuple(line for line in diff.stdout.splitlines() if line)
            if diff.returncode == 0
            else ()
        )
        base_res = runner.run("merge-base", ours_sha, theirs_sha, check=False)
        base_sha = base_res.stdout.strip() if base_res.returncode == 0 else None
        return GitMergeResult(
            commit_id=head,
            target_branch_name=target_branch_name,
            parent_commit_ids=(ours_sha, theirs_sha),
            base_commit_id=base_sha,
            changed_files=tuple(sorted(set(changed))),
            warnings=(),
        )

    @staticmethod
    def _read_tree(runner: GitRunner, sha: str) -> dict[str, tuple[str, str]]:
        result = {}
        listing = runner.run("ls-tree", "-r", "-z", sha, check=True)
        for entry in listing.stdout.split("\x00"):
            if not entry:
                continue
            meta, separator, path = entry.partition("\t")
            mode, kind, oid = meta.split()
            if not separator or kind != "blob" or mode not in {"100644", "100755"}:
                raise ConflictError(f"Unsupported Git tree mode {mode} for {path}")
            result[path] = (mode, oid)
        return result

    def rollback_ref(
        self,
        server_id: str,
        target_branch_name: str,
        *,
        from_sha: str,
        to_sha: str,
        target_worktree: Path | None = None,
    ) -> bool:
        repo_git = self._layout.repo_dir(server_id) / "repo.git"
        runner = self._open_runner(server_id)
        if target_worktree is not None:
            self._read_tree(runner, to_sha)
        env = runner._build_env()
        proc = self._run_git(
            [
                self._git_executable,
                "update-ref",
                f"refs/heads/{target_branch_name}",
                to_sha,
                from_sha,
            ],
            cwd=repo_git,
            env=env,
        )
        if proc.returncode != 0:
            return False
        if target_worktree is not None and Path(target_worktree).exists():
            try:
                self._run_git(
                    [self._git_executable, "reset", "--hard", to_sha],
                    cwd=Path(target_worktree),
                    env=env,
                    check=True,
                )
            except Exception:  # noqa: BLE001
                return False
        return True

    def create_forward_restore_commit(
        self,
        server_id: str,
        server_root: str | os.PathLike[str],
        target_sha: str,
        message: str,
    ) -> GitMergeResult:
        """Create a forward restore commit on ``main`` carrying ``target_sha``'s tree.

        The new commit ``R`` has ``target_sha``'s tree with the current
        ``main`` head as its single parent, so history only moves forward.
        Returns the existing ``main`` head unchanged when both trees already
        match. Raises before moving any ref when the ``main`` worktree is
        dirty or ``target_sha`` is not an ancestor of ``main``.
        """
        runner = self._open_runner(server_id)
        env = runner._build_env()
        repo_git = self._layout.repo_dir(server_id) / "repo.git"
        root = Path(server_root)

        def _resolve(ref: str) -> str | None:
            res = self._run_git(
                [self._git_executable, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                cwd=repo_git,
                env=env,
            )
            return res.stdout.decode().strip() or None if res.returncode == 0 else None

        main_head = _resolve("refs/heads/main")
        if main_head is None:
            raise NotFoundError("Branch 'main' not found")
        target_full = _resolve(target_sha)
        if target_full is None:
            raise NotFoundError(f"Commit '{target_sha}' not found")

        ancestor = self._run_git(
            [
                self._git_executable,
                "merge-base",
                "--is-ancestor",
                target_full,
                main_head,
            ],
            cwd=repo_git,
            env=env,
        )
        if ancestor.returncode != 0:
            raise ConflictError(
                "Forward restore target must be an ancestor of 'main'"
            )

        branches = GitBranchService(self._layout)
        main_info = branches.get_branch(server_id, root, "main")
        main_wt = (
            main_info.worktree_path
            if main_info is not None and main_info.worktree_path is not None
            else None
        )
        if main_wt is not None and main_info is not None and main_info.worktree_locked:
            from app.core.exceptions import BranchRuntimeActiveError

            raise BranchRuntimeActiveError(
                "Cannot forward-restore while the 'main' worktree runtime is active "
                f"({main_info.worktree_lock_reason or 'locked'}). Stop the server first."
            )
        if main_wt is not None:
            status = self._run_git(
                [
                    self._git_executable,
                    "status",
                    "--porcelain=v1",
                    "--untracked-files=all",
                    "--no-renames",
                ],
                cwd=main_wt,
                env=env,
            )
            if status.returncode == 0 and status.stdout.decode(errors="replace").strip():
                dirty = [
                    line[3:].strip()
                    for line in status.stdout.decode(errors="replace").splitlines()
                    if len(line) >= 4 and line[3:].strip()
                ]
                raise DirtyWorktreeError(
                    "main",
                    details={"branch": "main", "dirty_paths": dirty[:20]},
                )

        def _tree(ref: str) -> str:
            res = self._run_git(
                [self._git_executable, "rev-parse", f"{ref}^{{tree}}"],
                cwd=repo_git,
                env=env,
                check=True,
            )
            return res.stdout.decode().strip()

        self._read_tree(runner, target_full)
        self._read_tree(runner, main_head)
        target_tree = _tree(target_full)
        if target_tree == _tree(main_head):
            return GitMergeResult(
                commit_id=main_head,
                target_branch_name="main",
                parent_commit_ids=(main_head, target_full),
                base_commit_id=None,
                changed_files=(),
                warnings=("noop",),
            )

        ct = self._run_git(
            [
                self._git_executable,
                "commit-tree",
                target_tree,
                "-p",
                main_head,
                "-m",
                message,
            ],
            cwd=repo_git,
            env={
                **env,
                "GIT_AUTHOR_NAME": "ONX Manager",
                "GIT_AUTHOR_EMAIL": "onx-manager@localhost",
                "GIT_COMMITTER_NAME": "ONX Manager",
                "GIT_COMMITTER_EMAIL": "onx-manager@localhost",
            },
            check=True,
        )
        new_commit = ct.stdout.decode().strip()

        ur = self._run_git(
            [
                self._git_executable,
                "update-ref",
                "refs/heads/main",
                new_commit,
                main_head,
            ],
            cwd=repo_git,
            env=env,
        )
        if ur.returncode != 0:
            raise ConflictError("Branch 'main' head moved concurrently during restore")

        if main_wt is not None:
            try:
                self._run_git(
                    [self._git_executable, "reset", "--hard", new_commit],
                    cwd=main_wt,
                    env=runner._build_env(),
                    check=True,
                )
                hv = self._run_git(
                    [self._git_executable, "rev-parse", "HEAD"],
                    cwd=main_wt,
                    env=runner._build_env(),
                )
                if hv.stdout.decode().strip() != new_commit:
                    raise ConflictError("Worktree sync failed")
            except Exception:
                self.rollback_ref(
                    server_id,
                    "main",
                    from_sha=new_commit,
                    to_sha=main_head,
                    target_worktree=main_wt,
                )
                raise

        diff = runner.run("diff", "--name-only", main_head, new_commit, check=False)
        changed = (
            tuple(line for line in diff.stdout.splitlines() if line)
            if diff.returncode == 0
            else ()
        )
        return GitMergeResult(
            commit_id=new_commit,
            target_branch_name="main",
            parent_commit_ids=(main_head, target_full),
            base_commit_id=None,
            changed_files=changed,
            warnings=(),
        )

    def merge(
        self,
        server_id,
        server_root,
        target_branch_name,
        parent_commit_ids,
        message,
        *,
        dynamic_class_c=None,
        set_mergeable_array_keys=SET_MERGEABLE_ARRAY_KEYS,
        environment_choice=None,
        source_branch_name=None,
        ignore_source_dirty=False,
    ):
        server_root = Path(os.path.abspath(str(server_root)))
        runner = self._open_runner(server_id)
        branch_service = GitBranchService(
            self._layout, git_executable=self._git_executable, timeout=self._timeout
        )

        dynamic_class_c = set(dynamic_class_c or set())
        # load from service? caller passes; also merge with list_paths not available here (no session). Use passed.  # noqa: E501

        # Pre-merge clean worktree gate
        branches = branch_service.list_branches(server_id, server_root)
        worktrees_by_branch = {b.name: b for b in branches}
        target_wt = None
        if (
            target_branch_name in worktrees_by_branch
            and worktrees_by_branch[target_branch_name].worktree_path
        ):
            target_wt = worktrees_by_branch[target_branch_name].worktree_path
        # source worktree if branch

        # resolve parent refs
        def resolve_ref(ref):
            r = runner.run("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
            if r.returncode == 0:
                return r.stdout.strip()
            return None

        # parent_commit_ids[0] target, [1] source
        if len(parent_commit_ids) < 2:
            raise ConflictError("merge requires >=2 parents")
        # resolve ours_sha
        ours_sha = runner.run(
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/heads/{target_branch_name}^{{commit}}",
            check=False,
        )
        if ours_sha.returncode != 0:
            raise NotFoundError(f"Branch '{target_branch_name}' not found")
        ours_sha = ours_sha.stdout.strip()

        p0 = parent_commit_ids[0]
        # resolve p0 to commit
        p0_sha = None
        if p0 == target_branch_name:
            p0_sha = ours_sha
        else:
            # try as branch
            br = runner.run(
                "rev-parse", "--verify", "--quiet", f"refs/heads/{p0}^{{commit}}", check=False
            )
            if br.returncode == 0:  # noqa: SIM108
                p0_sha = br.stdout.strip()
            else:
                p0_sha = resolve_ref(p0)
        if p0_sha is None:
            raise NotFoundError(f"Parent commit '{p0}' not found on server '{server_id}'")
        p0_mismatch = p0_sha != ours_sha
        if p0_mismatch and not ours_sha.startswith(p0_sha):
            # Deferred until theirs is resolved: a retry of an already-landed
            # merge is recognized by its exact parent pair below.
            pass

        p1 = parent_commit_ids[1]
        theirs_sha = None
        br = runner.run(
            "rev-parse", "--verify", "--quiet", f"refs/heads/{p1}^{{commit}}", check=False
        )
        if br.returncode == 0:  # noqa: SIM108
            theirs_sha = br.stdout.strip()
        else:
            theirs_sha = resolve_ref(p1)
        if theirs_sha is None:
            raise NotFoundError(f"Parent commit '{p1}' not found on server '{server_id}'")

        # Idempotent retry: the exact merge already landed on the target ref.
        if p0_mismatch:
            if self.commit_parents(server_id, ours_sha) == (p0_sha, theirs_sha):
                diff = runner.run("diff", "--name-only", p0_sha, ours_sha, check=False)
                changed_existing = (
                    tuple(sorted({line for line in diff.stdout.splitlines() if line}))
                    if diff.returncode == 0
                    else ()
                )
                mb_existing = runner.run("merge-base", p0_sha, theirs_sha, check=False)
                return GitMergeResult(
                    commit_id=ours_sha,
                    target_branch_name=target_branch_name,
                    parent_commit_ids=(p0_sha, theirs_sha),
                    base_commit_id=(
                        mb_existing.stdout.strip() if mb_existing.returncode == 0 else None
                    ),
                    changed_files=changed_existing,
                    warnings=(),
                )
            raise ConflictError(
                f"Target branch '{target_branch_name}' head moved from '{p0}' to '{ours_sha}'"
            )

        # source worktree if branch with worktree
        requested_source_branch = source_branch_name
        source_wt = None
        source_branch_name = None
        if requested_source_branch and requested_source_branch in worktrees_by_branch:
            source_branch_name = requested_source_branch
        elif (
            runner.run(
                "rev-parse", "--verify", "--quiet", f"refs/heads/{p1}", check=False
            ).returncode
            == 0
            and p1 in worktrees_by_branch
        ):
            source_branch_name = p1
        else:
            # Pinned parent SHAs carry no branch name: match the source head
            # back to the branch whose worktree must stay clean.
            for candidate, info in worktrees_by_branch.items():
                if not info.worktree_path:
                    continue
                head_res = runner.run(
                    "rev-parse",
                    "--verify",
                    "--quiet",
                    f"refs/heads/{candidate}^{{commit}}",
                    check=False,
                )
                if head_res.returncode == 0 and head_res.stdout.strip() == theirs_sha:
                    source_branch_name = candidate
                    break
        if source_branch_name is not None:
            source_info = worktrees_by_branch.get(source_branch_name)
            if source_info is not None:
                source_wt = source_info.worktree_path

        # clean worktree gate
        def dirty_paths_in(wt):
            if wt is None:
                return []
            r = runner.run(
                "status",
                "--porcelain=v1",
                "-z",
                "--untracked-files=all",
                "--no-renames",
                cwd=wt,
            )
            out = []
            # parse NUL-separated entries
            entries = r.stdout.split("\x00")
            for e in entries:
                if not e:
                    continue
                # format: XY path
                if len(e) < 4:
                    continue
                status = e[:2]
                path = e[3:]
                from app.core.allowlist import classify as _cls

                cls = _cls(path, dynamic_class_c=frozenset(dynamic_class_c))
                tracked_dirty = status.strip() != "" and status != "??"
                untracked = status == "??"
                if tracked_dirty:
                    out.append(path)
                    continue
                if untracked:
                    if cls in ("C", "E"):
                        continue
                    out.append(path)
            return out

        dirty_checks = [(target_branch_name, target_wt)]
        if not ignore_source_dirty:
            dirty_checks.append(
                ((source_branch_name or p1) if source_wt else None, source_wt)
            )
        for branch_name, wt in dirty_checks:
            if wt is None:
                continue
            dp = dirty_paths_in(wt)
            if dp:
                raise DirtyWorktreeError(
                    branch=branch_name or "",
                    details={"branch": branch_name or "", "dirty_paths": dp[:20]},
                )

        # merge base
        mb = runner.run("merge-base", ours_sha, theirs_sha, check=False)
        base_sha = mb.stdout.strip() if mb.returncode == 0 else None

        base_tree = self._read_tree(runner, base_sha) if base_sha else {}
        ours_tree = self._read_tree(runner, ours_sha)
        theirs_tree = self._read_tree(runner, theirs_sha)

        all_paths = set(base_tree) | set(ours_tree) | set(theirs_tree)

        def _hardened_env(extra=None):
            env = runner._build_env() if hasattr(runner, "_build_env") else {}
            env = dict(env)
            if extra:
                env.update(extra)
            return env

        def cat_blob(oid):
            if oid is None:
                return None
            env = _hardened_env()
            proc = self._run_git(
                [self._git_executable, "cat-file", "blob", oid],
                cwd=self._layout.repo_dir(server_id) / "repo.git",
                env=env,
            )
            if proc.returncode != 0:
                raise GitCommandError("git cat-file failed", command="cat-file", returncode=proc.returncode, stderr=proc.stderr.decode("utf-8","replace"))  # noqa: E501
            return proc.stdout

        def oid_of(tree, path):
            return tree.get(path, (None, None))[1]

        lock_path = "onx-jars.lock.json"
        target_oid = oid_of(ours_tree, lock_path)
        source_oid = oid_of(theirs_tree, lock_path)
        selected_tree = None
        if environment_choice not in (None, "source", "target"):
            raise ConflictError("Unknown server setup")
        if target_oid and source_oid and (target_oid != source_oid or environment_choice):
            target = parse_lockfile(cat_blob(target_oid))
            source = parse_lockfile(cat_blob(source_oid))
            if runtime_identity(target) != runtime_identity(source):
                if not environment_choice:
                    def properties(tree):
                        data = cat_blob(oid_of(tree, "server.properties"))
                        return (data or b"").decode("utf-8", "replace")

                    error = ConflictError("Choose which server setup to use.")
                    error.code = "ENVIRONMENT_CHOICE_REQUIRED"
                    error.details = {
                        "target": environment_summary(target_branch_name, ours_sha, target, source),
                        "source": environment_summary(
                            requested_source_branch or source_branch_name or p1,
                            theirs_sha,
                            source,
                            target,
                        ),
                        "online_mode_warning": disables_online_mode(
                            properties(ours_tree), properties(theirs_tree)
                        ),
                    }
                    raise error
                selected_tree = theirs_tree if environment_choice == "source" else ours_tree
        elif environment_choice:
            raise ConflictError("Both branches need a valid server setup")

        def check_content(path, content):
            if len(content) > MAX_GIT_TRACKED_FILE_BYTES:
                raise OversizedGitTrackedFileError(path, len(content), MAX_GIT_TRACKED_FILE_BYTES)
            if _find_conflict_markers(content):
                raise ConflictError("conflict markers found")
            assert_no_secrets(path, content)

        conflicts = []
        warnings = []
        merged_blobs = {}  # path -> bytes or None
        merged_oids = {}  # path -> existing blob OID resolved without reading bytes
        # classify dynamic
        # We need dynamic_class_c set passed; also could load? no session. Use passed.

        for relpath in sorted(all_paths):
            validate_canonical_relpath(relpath)
            if relpath == ".gitattributes":
                merged_blobs[relpath] = scrub_gitattributes(
                    PANEL_GITATTRIBUTES_CONTENT
                )
                continue
            cls = classify(relpath, dynamic_class_c=frozenset(dynamic_class_c))
            if cls in ("C", "E", "QUARANTINE", "REJECT-PATH"):
                if cls == "C" or relpath in dynamic_class_c:
                    warnings.append(
                        f"'{relpath}' is classified as Class C and was excluded from the merged Git tree"  # noqa: E501
                    )
                continue

            base_oid = oid_of(base_tree, relpath)
            ours_oid = oid_of(ours_tree, relpath)
            theirs_oid = oid_of(theirs_tree, relpath)

            is_lockfile = relpath == "onx-jars.lock.json"
            if selected_tree is not None:
                selected_oid = oid_of(selected_tree, relpath)
                if selected_oid is not None:
                    if is_lockfile or cls == "B":
                        check_content(relpath, cat_blob(selected_oid))
                    merged_oids[relpath] = selected_oid
                continue
            if not is_lockfile and ours_oid == theirs_oid:
                if ours_oid is not None:
                    merged_oids[relpath] = ours_oid
                continue
            if not is_lockfile and cls != "B":
                if base_oid == ours_oid and ours_oid != theirs_oid:
                    if theirs_oid is not None:
                        merged_oids[relpath] = theirs_oid
                    continue
                if base_oid == theirs_oid and theirs_oid != ours_oid:
                    if ours_oid is not None:
                        merged_oids[relpath] = ours_oid
                    continue
            base_bytes = cat_blob(base_oid) if base_oid else (b"" if base_oid is not None else None)
            # if path absent, oid None -> None bytes
            if base_oid is None and relpath in base_tree:
                base_bytes = b""
            if relpath not in base_tree:
                base_bytes = None
            ours_bytes = (
                cat_blob(ours_oid) if ours_oid else (b"" if (ours_oid is not None) else None)
            )
            if ours_oid is None and relpath not in ours_tree:
                ours_bytes = None
            theirs_bytes = (
                cat_blob(theirs_oid) if theirs_oid else (b"" if (theirs_oid is not None) else None)
            )
            if theirs_oid is None and relpath not in theirs_tree:
                theirs_bytes = None

            diverged = (
                base_oid != ours_oid and base_oid != theirs_oid and ours_oid != theirs_oid
            )
            if (
                not is_lockfile
                and diverged
                and (
                    _is_binary_path(relpath, cls)
                    or _contains_nul(base_bytes, ours_bytes, theirs_bytes)
                )
            ):
                def _binary_label(data: bytes | None) -> str | None:
                    return f"<binary:{len(data)} bytes>" if data is not None else None

                conflicts.append(
                    {
                        "path": relpath,
                        "key_path": "",
                        "reason": "binary-conflict",
                        "base": _binary_label(base_bytes),
                        "ours": _binary_label(ours_bytes),
                        "theirs": _binary_label(theirs_bytes),
                    }
                )
                continue

            if relpath == "onx-jars.lock.json":
                outcome = merge_lockfile_bytes(relpath, base_bytes, ours_bytes, theirs_bytes)
            elif cls == "B":
                outcome = merge_class_b_file(
                    relpath,
                    base_bytes,
                    ours_bytes,
                    theirs_bytes,
                    set_mergeable_array_keys=set_mergeable_array_keys,
                )
            else:
                # code-class / other tracked: use git merge-file fallback
                # fast paths
                if ours_bytes == theirs_bytes:
                    outcome_content = ours_bytes
                    outcome = None
                elif base_bytes is not None and ours_bytes == base_bytes:
                    outcome_content = theirs_bytes
                    outcome = None
                elif base_bytes is not None and theirs_bytes == base_bytes:
                    outcome_content = ours_bytes
                    outcome = None
                else:
                    # use git merge-file
                    outcome = None
                    # write temp files
                    with tempfile.TemporaryDirectory() as td:
                        base_p = Path(td) / "base"
                        ours_p = Path(td) / "ours"
                        theirs_p = Path(td) / "theirs"
                        base_p.write_bytes(base_bytes or b"")
                        ours_p.write_bytes(ours_bytes or b"")
                        theirs_p.write_bytes(theirs_bytes or b"")
                        r = runner.run(
                            "merge-file",
                            "-p",
                            "-L",
                            "ours",
                            "-L",
                            "base",
                            "-L",
                            "theirs",
                            str(ours_p),
                            str(base_p),
                            str(theirs_p),
                            check=False,
                        )
                        if r.returncode == 0:
                            outcome_content = r.stdout.encode("utf-8", errors="surrogateescape")
                            outcome = None
                        else:
                            # conflict
                            conflicts.append(
                                {
                                    "path": relpath,
                                    "key_path": "",
                                    "reason": "text-hunk-conflict",
                                    "base": redact_conflict_value(
                                        relpath,
                                        "",
                                        base_bytes.decode("utf-8", "replace")
                                        if base_bytes
                                        else None,
                                    ),
                                    "ours": redact_conflict_value(
                                        relpath,
                                        "",
                                        ours_bytes.decode("utf-8", "replace")
                                        if ours_bytes
                                        else None,
                                    ),
                                    "theirs": redact_conflict_value(
                                        relpath,
                                        "",
                                        theirs_bytes.decode("utf-8", "replace")
                                        if theirs_bytes
                                        else None,
                                    ),
                                }
                            )
                            outcome_content = None
                            outcome = "conflict"
                    if outcome == "conflict":
                        continue
                    if outcome is None and outcome_content is not None:
                        merged_blobs[relpath] = outcome_content
                        continue
                    continue
                if outcome is None:
                    # fast path handled; None means the path is deleted on both sides
                    if outcome_content is not None:
                        merged_blobs[relpath] = outcome_content
                    continue

            if outcome is not None:
                if outcome.conflicts:
                    for c in outcome.conflicts:
                        conflicts.append(c.to_dict() if hasattr(c, "to_dict") else c)
                    for w in getattr(outcome, "warnings", ()):
                        warnings.append(w)
                    continue
                # enforce checks for class B
                if cls == "B" or relpath == "onx-jars.lock.json":
                    content = outcome.content
                    if content is not None:
                        check_content(relpath, content)
                if outcome.content is None:
                    # deleted
                    pass
                else:
                    if outcome.content is not None:
                        merged_blobs[relpath] = outcome.content
                for w in outcome.warnings:
                    warnings.append(w)

        if conflicts:
            raise MergeConflictError(conflicts=conflicts, warnings=warnings)

        # case collision gate
        final_paths = set(merged_blobs) | set(merged_oids)
        _assert_no_case_collisions(final_paths, final_paths)  # noqa: E501

        # stage into temp index
        repo_git = self._layout.repo_dir(server_id) / "repo.git"
        index_path = repo_git / f".merge-index-{uuid.uuid4().hex}"
        env = runner._build_env()
        env["GIT_INDEX_FILE"] = str(index_path)
        try:
            # Seed the temporary index from the target tree, then apply the merged blobs.
            self._run_git(
                [self._git_executable, "read-tree", ours_sha],
                cwd=repo_git,
                env=env,
                check=True,
            )
            # Remove paths deleted in the merged tree.
            hashed_oids: dict[str, str] = {}
            for path in list(ours_tree.keys()):
                if path not in final_paths and path != ".gitattributes":
                    self._run_git(
                        [self._git_executable, "rm", "--cached", "--ignore-unmatch", "--", path],
                        cwd=repo_git,
                        env=env,
                    )
            for path, content in merged_blobs.items():
                p = self._run_git(
                    [self._git_executable, "hash-object", "-w", "--no-filters", "--stdin"],
                    cwd=repo_git,
                    env=env,
                    input_bytes=content,
                )
                if p.returncode != 0:
                    raise GitCommandError(
                        "git hash-object failed",
                        command="hash-object",
                        returncode=p.returncode,
                        stderr=p.stderr.decode("utf-8", "replace"),
                    )
                oid = p.stdout.decode().strip()
                hashed_oids[path] = oid
                if path in ours_tree:
                    mode = ours_tree[path][0]
                elif path in theirs_tree:
                    mode = theirs_tree[path][0]
                else:
                    mode = "100644"
                self._run_git(
                    [
                        self._git_executable,
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"{mode},{oid},{path}",
                    ],
                    cwd=repo_git,
                    env=env,
                    check=True,
                )
            trees = (
                (selected_tree,)
                if selected_tree is not None
                else (ours_tree, theirs_tree, base_tree)
            )
            for path, oid in merged_oids.items():
                entry = next(tree[path] for tree in trees if oid_of(tree, path) == oid)
                if ours_tree.get(path) == entry:
                    continue
                mode = entry[0]
                self._run_git(
                    [
                        self._git_executable,
                        "update-index",
                        "--add",
                        "--cacheinfo",
                        f"{mode},{oid},{path}",
                    ],
                    cwd=repo_git,
                    env=env,
                    check=True,
                )
            # write tree
            wt = self._run_git(
                [self._git_executable, "write-tree"],
                cwd=repo_git,
                env=env,
                check=True,
            )
            tree_oid = wt.stdout.decode().strip()

            # commit-tree
            ct = self._run_git(
                [
                    self._git_executable,
                    "commit-tree",
                    tree_oid,
                    "-p",
                    ours_sha,
                    "-p",
                    theirs_sha,
                    "-m",
                    message,
                ],
                cwd=repo_git,
                env={
                    **env,
                    "GIT_AUTHOR_NAME": "ONX Manager",
                    "GIT_AUTHOR_EMAIL": "onx-manager@localhost",
                    "GIT_COMMITTER_NAME": "ONX Manager",
                    "GIT_COMMITTER_EMAIL": "onx-manager@localhost",
                },
                check=True,
            )
            new_commit = ct.stdout.decode().strip()
            if selected_tree is not None:
                # Blob equality also verifies every runtime field and managed artifact.
                actual = runner.run("rev-parse", "--verify", f"{new_commit}:{lock_path}")
                if actual.stdout.strip() != oid_of(selected_tree, lock_path):
                    raise ConflictError("Merged setup differs from the selected branch")

            # update-ref CAS
            ur = self._run_git(
                [
                    self._git_executable,
                    "update-ref",
                    f"refs/heads/{target_branch_name}",
                    new_commit,
                    ours_sha,
                ],
                cwd=repo_git,
                env=env,
            )
            if ur.returncode != 0:
                raise ConflictError("Target branch head moved concurrently during merge")

            # sync worktree
            if target_wt is not None and target_wt.exists():
                try:
                    self._run_git(
                        [self._git_executable, "reset", "--hard", new_commit],
                        cwd=target_wt,
                        env=runner._build_env(),
                        check=True,
                    )
                    hv = self._run_git(
                        [self._git_executable, "rev-parse", "HEAD"],
                        cwd=target_wt,
                        env=runner._build_env(),
                    )
                    if hv.stdout.decode().strip() != new_commit:
                        raise ConflictError("Worktree sync failed")
                except Exception:
                    self.rollback_ref(
                        server_id,
                        target_branch_name,
                        from_sha=new_commit,
                        to_sha=ours_sha,
                        target_worktree=target_wt,
                    )
                    raise

            changed_paths = []
            for pth, oid in hashed_oids.items():
                if pth not in ours_tree or ours_tree[pth][1] != oid:
                    changed_paths.append(pth)
            for pth, oid in merged_oids.items():
                if pth not in ours_tree or ours_tree[pth][1] != oid:
                    changed_paths.append(pth)
            for pth in ours_tree:
                if pth not in final_paths and pth != ".gitattributes":
                    changed_paths.append(pth)
            return GitMergeResult(
                commit_id=new_commit,
                target_branch_name=target_branch_name,
                parent_commit_ids=(ours_sha, theirs_sha),
                base_commit_id=base_sha,
                changed_files=tuple(sorted(set(changed_paths))),
                target_worktree=target_wt,
                warnings=tuple(warnings),
            )
        finally:
            try:  # noqa: SIM105
                index_path.unlink(missing_ok=True)
            except Exception:
                pass
