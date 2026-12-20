"""Git sub-repository status parsing, scoped commit, health, and provisioning utilities.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Wraps Git CLI invocations (via `process_utils.run_command`) for Drift's internal
`render/` and `install/` Git repositories as well as workspace health checks.
Note: `get_git_toplevel()` is a pure Git lookup and must never be used to locate
the Drift workspace root (see `utils/workspace_root.py`).

Pipeline Architecture:
    1. Porcelain Status Inspection & Parsing:
         get_git_status_porcelain(repo_path, pkg_path)
           -> `git status --porcelain -uall`
           -> filters lines via _check_is_trackable_porcelain_line()
                -> unquote_git_path() (_replace_git_c_escape) + check_is_trackable()
         has_uncommitted_modifications(repo_path, sub_path) -> bool(get_git_status_porcelain)
         parse_git_status_porcelain(repo_path, pkg_name) -> GitStatusChanges
           -> _split_porcelain_paths() -> _parse_rename_entry() / unquote_git_path()
              + _normalize_pkg_relative_path() (`T` -> modified, `C` -> added)

    2. Scoped Staging & Commit Pipelines:
         commit_repo_changes(repo_path, commit_message, target_pkgs, repo_name)
           -> _resolve_pkg_stage_targets() (_is_pkg_stageable) + optional state.toml
           -> `git add` -> has_uncommitted_modifications()
           -> `git commit` (or _unstage_repo_targets() when nothing trackable remains)
         commit_staged_repo_changes(repo_path, commit_message, repo_name)
           -> `git diff --cached --quiet` -> `git commit` (never alters working tree)

    3. Repository Health, Identity & Provisioning:
         assert_git_repository_health(dir_path)
           -> is_git_tracked -> is_bare_repository / is_detached_head / is_merge_or_rebase_in_progress
         assert_repo_can_commit(repo_path) -> check_repo_can_commit(repo_path)
         git_init_repo / configure_repo_git_user / check_repo_git_user_synced / append_to_gitignore

Layers (ordered bottom-up by dependency):
    Layer 1: Status Models & Porcelain Path Decoding
        - GitRename(old_path, new_path): Dataclass representing a renamed path pair
        - GitStatusChanges(added, modified, deleted, renamed):
          Structured porcelain status with `has_changes` and `all_paths()`
        - _replace_git_c_escape(match) -> bytes:
          Decodes single C-escape tokens and octal UTF-8 byte escapes
        - unquote_git_path(path_str) -> str:
          Unquotes Git `core.quotePath` double-quoted paths via _replace_git_c_escape
        - GitNameStatusEntry(status, path, old_path) &
          parse_git_name_status_line(line) -> Optional[GitNameStatusEntry]:
          Splits tab-separated `git diff --name-status` lines (incl. `R`/`C` old/new pairs)
          and unquotes every path token
        - _normalize_pkg_relative_path(path, pkg_name) -> Path:
          Strips leading `pkg_name/` prefix via to_relative_path
        - _check_is_paired_porcelain_status(index_stat, work_stat) -> bool &
          _split_porcelain_paths(line) -> Tuple[str, Optional[str]]:
          Splits `'old -> new'` strictly for `R`/`C` entries (plain names containing `' -> '` stay intact)
        - _parse_rename_entry(old_str, new_str, pkg_name) -> GitRename:
          Unquotes and normalizes a rename pair to package-relative paths
        - _check_is_trackable_porcelain_line(line, repo_path) -> bool:
          Unquotes porcelain path and delegates to check_is_trackable

    Layer 2: Repository Inspection, Health & Identity Predicates
        - Porcelain Status Queries:
            * get_git_status_porcelain(repo_path, pkg_path) -> List[str]
            * has_uncommitted_modifications(repo_path, sub_path) -> bool
            * parse_git_status_porcelain(repo_path, pkg_name) -> GitStatusChanges
        - Repository Health & Discovery:
            * is_git_tracked(dir_path) -> bool
            * get_git_toplevel(dir_path) -> Path
            * check_is_repo_work_tree_root(dir_path) -> bool
            * is_bare_repository(dir_path) -> bool
            * is_detached_head(dir_path) -> bool
            * is_merge_or_rebase_in_progress(dir_path) -> bool
            * assert_git_repository_health(dir_path) -> None
        - Identity Verification:
            * check_repo_can_commit(repo_path) -> Optional[str]
            * assert_repo_can_commit(repo_path) -> None
            * check_repo_git_user_synced(repo_path, expected_name, expected_email) -> Optional[str]

    Layer 3: Scoped Staging, Commit & Repository Provisioning Pipelines
        - Staging Target Resolution & Unstaging:
            * _is_pkg_stageable(repo_path, pkg) -> bool
            * _resolve_pkg_stage_targets(repo_path, target_pkgs) -> List[str]
            * _unstage_repo_targets(repo_path, stage_targets) -> None
        - Commit Pipelines:
            * commit_repo_changes(repo_path, commit_message, target_pkgs, repo_name) -> bool
            * commit_staged_repo_changes(repo_path, commit_message, repo_name) -> bool
        - Provisioning & Configuration:
            * git_init_repo(dir_path, name) -> bool
            * configure_repo_git_user(repo_path, user_name, user_email) -> None
            * append_to_gitignore(drift_root, folders_to_ignore) -> None
===============================================================================
"""

import os
import re
import logging
import subprocess
from pathlib import Path
from typing import List, Optional, Sequence, Tuple, Union
from dataclasses import dataclass, field

from .process_utils import run_command
from .file_inspect import check_is_trackable
from .env_utils import get_env_value
from .func_utils import branch
from .path_utils import as_posix, to_relative_path
from ..core.exceptions import mark_logged

logger = logging.getLogger(__name__)


@dataclass
class GitRename:
    """Represents a file rename in git."""
    old_path: Path
    new_path: Path


@dataclass
class GitStatusChanges:
    """Structured representation of git status porcelain changes."""
    added: List[Path] = field(default_factory=list)
    modified: List[Path] = field(default_factory=list)
    deleted: List[Path] = field(default_factory=list)
    renamed: List[GitRename] = field(default_factory=list)

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.modified or self.deleted or self.renamed)

    def all_paths(self) -> List[Path]:
        paths = list(self.added) + list(self.modified) + list(self.deleted)
        for r in self.renamed:
            paths.append(r.new_path)
        return paths


_GIT_C_ESCAPE_BYTES = {
    b"a": b"\x07",
    b"b": b"\x08",
    b"f": b"\x0c",
    b"n": b"\x0a",
    b"r": b"\x0d",
    b"t": b"\x09",
    b"v": b"\x0b",
    b"\\": b"\\",
    b'"': b'"',
}

_GIT_C_UNESCAPE_RE = re.compile(rb'\\([0-7]{1,3}|[abfnrtv\\"])')

# Status codes whose entries carry an `old -> new` (porcelain) / `old<TAB>new` (name-status) path pair.
_GIT_PAIRED_PATH_STATUSES = frozenset(("R", "C"))


def _replace_git_c_escape(match: "re.Match[bytes]") -> bytes:
    token = match.group(1)
    if token in _GIT_C_ESCAPE_BYTES:
        return _GIT_C_ESCAPE_BYTES[token]
    return bytes([int(token, 8) & 0xFF])


def unquote_git_path(path_str: str) -> str:
    """Unquotes a Git C-style quoted path string (e.g. from `git status --porcelain` or `git diff`).

    When a path contains spaces, backslashes, quotes, or non-ASCII bytes (under `core.quotePath=true`),
    Git wraps the path in double quotes and encodes special characters using C-style escapes (`\\\\`,
    `\\"`, `\\t`) and 3-digit octal UTF-8 byte sequences (`\\344\\270\\255`).
    """
    s = path_str.strip()
    if len(s) < 2 or not (s.startswith('"') and s.endswith('"')):
        return s

    inner = s[1:-1]
    if "\\" not in inner:
        return inner

    unescaped = _GIT_C_UNESCAPE_RE.sub(_replace_git_c_escape, inner.encode("utf-8"))
    return unescaped.decode("utf-8", errors="replace")


@dataclass(frozen=True)
class GitNameStatusEntry:
    """A decoded `git diff --name-status` entry (POSIX repo-relative paths, C-quotes removed).

    `status` is the single-letter change code (`A`, `C`, `D`, `M`, `R`, `T`, ...) with any rename/copy
    similarity score stripped; `old_path` is set only for `R`/`C` entries.
    """
    status: str
    path: str
    old_path: Optional[str] = None


def parse_git_name_status_line(line: str) -> Optional[GitNameStatusEntry]:
    """Parses one tab-separated `git diff --name-status` line, returning None for malformed lines.

    Handles `Rxxx<TAB>old<TAB>new` / `Cxxx<TAB>old<TAB>new` pairs and decodes every path token via
    `unquote_git_path()` (spaces, quotes, and non-ASCII names emitted under `core.quotePath`).
    """
    tokens = line.rstrip("\r\n").split("\t")
    if len(tokens) < 2 or not tokens[0]:
        return None
    status = tokens[0][0]
    paths: Tuple[str, ...] = tuple(map(unquote_git_path, tokens[1:]))
    if status in _GIT_PAIRED_PATH_STATUSES:
        return branch(
            len(paths) == 2,
            lambda: GitNameStatusEntry(status=status, path=paths[1], old_path=paths[0]),
            lambda: None,
        )
    return branch(
        len(paths) == 1,
        lambda: GitNameStatusEntry(status=status, path=paths[0]),
        lambda: None,
    )


def _check_is_paired_porcelain_status(index_stat: str, work_stat: str) -> bool:
    """Returns True when a porcelain XY status code denotes a rename/copy (`old -> new`) entry."""
    return bool({index_stat, work_stat} & _GIT_PAIRED_PATH_STATUSES)


def _split_porcelain_paths(line: str) -> Tuple[str, Optional[str]]:
    """Splits a porcelain v1 line into `(new_path_str, old_path_str_or_None)` (still C-quoted).

    Only rename/copy entries (`R`/`C` in either status column) carry an `old -> new` pair, so a
    plain path literally containing `' -> '` is never mistaken for a rename. Preserves leading/trailing
    spaces in unquoted paths (only stripping trailing line breaks).
    """
    path_str = line[3:].rstrip("\r\n")
    if not _check_is_paired_porcelain_status(line[0], line[1]) or " -> " not in path_str:
        return path_str, None
    old_str, new_str = path_str.split(" -> ", 1)
    return new_str, old_str


def _check_is_trackable_porcelain_line(line: str, repo_path: Path) -> bool:
    """Checks whether a single `git status --porcelain` line refers to a trackable path."""
    if len(line) < 4:
        return False
    new_str, _ = _split_porcelain_paths(line)
    return check_is_trackable(Path(unquote_git_path(new_str)), base_dir=repo_path)


def get_git_status_porcelain(
    repo_path: Path,
    pkg_path: Optional[Union[str, Path]] = None,
) -> List[str]:
    """Returns the trackable output lines of git status --porcelain for a given repository and package/sub path."""
    if not repo_path.exists():
        return []
    cmd = ["git", "-C", repo_path.as_posix(), "status", "--porcelain", "-uall"]
    if pkg_path:
        cmd.extend(["--", as_posix(pkg_path)])
    # check=False is intentional: non-zero returncode indicates error/clean/untracked, handled explicitly below.
    res = run_command(cmd, text=True, check=False, suppress_output=True)
    if res.returncode != 0 or not res.stdout or not res.stdout.strip():
        return []
    return [
        line
        for line in res.stdout.splitlines()
        if _check_is_trackable_porcelain_line(line, repo_path)
    ]


def has_uncommitted_modifications(
    repo_path: Path,
    sub_path: Optional[Union[Path, str]] = None,
) -> bool:
    """Checks if a git repository (or a specific path inside it) has uncommitted local modifications.

    Uncommitted modifications include staged changes, unstaged changes, and untracked files.
    """
    return bool(get_git_status_porcelain(repo_path, sub_path))


def _normalize_pkg_relative_path(path: Path, pkg_name: Optional[str]) -> Path:
    """Trims leading pkg_name directory prefix from path if present."""
    return to_relative_path(path, Path(pkg_name)) if pkg_name else path


def _parse_rename_entry(
    old_str: str,
    new_str: str,
    pkg_name: Optional[str] = None,
) -> GitRename:
    """Unquotes a git rename `(old, new)` path pair and normalizes both into a GitRename object."""
    old_p = Path(unquote_git_path(old_str))
    new_p = Path(unquote_git_path(new_str))
    return GitRename(
        old_path=_normalize_pkg_relative_path(old_p, pkg_name),
        new_path=_normalize_pkg_relative_path(new_p, pkg_name),
    )


def parse_git_status_porcelain(
    repo_path: Path,
    pkg_name: Optional[str] = None,
) -> GitStatusChanges:
    """Parses git status --porcelain for a repository (scoped to pkg_name) into GitStatusChanges.

    Status mapping: `R` -> renamed; `C` (copy) and `?`/`A` -> added (new path); `D` -> deleted;
    `M`/`T` (content or file <-> symlink typechange) -> modified.
    """
    lines = get_git_status_porcelain(
        repo_path,
        f"{pkg_name}/" if pkg_name else None,
    )
    if not lines:
        return GitStatusChanges()

    added: List[Path] = []
    modified: List[Path] = []
    deleted: List[Path] = []
    renamed: List[GitRename] = []

    for line in filter(lambda ln: len(ln) >= 4, lines):
        stats = {line[0], line[1]}
        new_str, old_str = _split_porcelain_paths(line)

        if old_str is not None and "R" in stats:
            # Handle `RD` (renamed in index, then deleted from working tree): the destination no
            # longer exists, so record old_path as deleted rather than emitting a broken rename.
            if line[1] == "D":
                deleted.append(_normalize_pkg_relative_path(Path(unquote_git_path(old_str)), pkg_name))
            else:
                renamed.append(_parse_rename_entry(old_str, new_str, pkg_name))
            continue

        rel_p = _normalize_pkg_relative_path(Path(unquote_git_path(new_str)), pkg_name)

        if stats & {"?", "A", "C"}:
            added.append(rel_p)
        elif "D" in stats:
            deleted.append(rel_p)
        elif stats & {"M", "T", "R"}:
            modified.append(rel_p)

    return GitStatusChanges(added=added, modified=modified, deleted=deleted, renamed=renamed)


def _is_pkg_stageable(repo_path: Path, pkg: str) -> bool:
    """Checks if a package folder exists on disk or has files tracked in git."""
    if (repo_path / pkg).is_dir():
        return True
    # check=False is intentional: exit code indicates untracked folder/missing files.
    res = run_command(
        ["git", "-C", repo_path.as_posix(), "ls-files", f"{pkg}/"],
        text=True,
        check=False,
        suppress_output=True,
    )
    return bool(res.returncode == 0 and res.stdout and res.stdout.strip())


def _resolve_pkg_stage_targets(repo_path: Path, target_pkgs: Sequence[str]) -> List[str]:
    """Filters target packages to those that exist on disk or are tracked in git."""
    return [f"{pkg}/" for pkg in target_pkgs if _is_pkg_stageable(repo_path, pkg)]


def _unstage_repo_targets(repo_path: Path, stage_targets: Sequence[str]) -> None:
    """Unstages staged paths without failing on unborn-HEAD repositories."""
    git_base = ["git", "-C", repo_path.as_posix()]
    has_head = (
        run_command(
            [*git_base, "rev-parse", "--verify", "-q", "HEAD"],
            text=True,
            check=False,
            suppress_output=True,
        ).returncode
        == 0
    )
    unstage_args: List[str] = branch(
        has_head,
        lambda: ["reset", "-q", "--", *stage_targets],
        bool(stage_targets),
        lambda: ["rm", "--cached", "--ignore-unmatch", "-r", "-q", "--", *stage_targets],
        lambda: ["read-tree", "--empty"],
    )
    run_command([*git_base, *unstage_args], text=True, check=False, suppress_output=True)


def commit_repo_changes(
    repo_path: Path,
    commit_message: str,
    target_pkgs: Sequence[str] = (),
    repo_name: str = "repository",
) -> bool:
    """Stages and commits changes in a git repository.

    Handles pathspec existence and git tracking for scoped commits.

    Args:
        repo_path: Root path of the target Git repository.
        commit_message: Commit message string.
        target_pkgs: Package names to scope staging/committing to; an empty sequence ``()`` stages and commits all repository changes.
        repo_name: Human-readable repository label for error messages.

    Returns:
        True if a commit was made, False otherwise.
    """
    if not repo_path.exists():
        raise FileNotFoundError(f"{repo_name} directory does not exist: {repo_path}")

    # 1. Stage changes (scoped to package folders if provided, otherwise all changes)
    if target_pkgs:
        stage_targets = _resolve_pkg_stage_targets(repo_path, target_pkgs)
        if (repo_path / "state.toml").exists():
            stage_targets.append("state.toml")

        if not stage_targets:
            # Nothing to add for these specific packages
            return False

        add_cmd = ["git", "-C", repo_path.as_posix(), "add", *stage_targets]
    else:
        stage_targets: List[str] = []
        add_cmd = ["git", "-C", repo_path.as_posix(), "add", "-A"]

    try:
        run_command(add_cmd, text=True)
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to stage changes in {repo_name}. Stderr: {e.stderr}")
        raise mark_logged(RuntimeError(f"Failed to stage changes in {repo_name}: {e.stderr}")) from e

    # 2. Check if there are uncommitted modifications to commit
    if target_pkgs:
        has_changes = any(
            has_uncommitted_modifications(repo_path, f"{pkg}/") for pkg in target_pkgs
        ) or (
            (repo_path / "state.toml").exists()
            and has_uncommitted_modifications(repo_path, "state.toml")
        )
    else:
        has_changes = has_uncommitted_modifications(repo_path)

    if not has_changes:
        # Unstage whatever `git add` just picked up (e.g. non-trackable temp files or render-only
        # control-plane artifacts) so it never leaks into a later, unrelated commit.
        _unstage_repo_targets(repo_path, stage_targets)
        return False

    # 3. Perform git commit with the given commit message
    try:
        run_command(
            ["git", "-C", repo_path.as_posix(), "commit", "-m", commit_message],
            text=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to commit changes in {repo_name}. Stderr: {e.stderr}")
        raise mark_logged(RuntimeError(f"Failed to commit changes in {repo_name}: {e.stderr}")) from e


def commit_staged_repo_changes(
    repo_path: Path,
    commit_message: str,
    repo_name: str = "repository",
) -> bool:
    """Commits already-staged changes in a git repository.

    Verifies that changes are present in the staged index ('git diff --cached --quiet')
    before executing git commit. Never modifies working tree or unstaged files.
    Returns True if a commit was made, False otherwise.
    """
    if not repo_path.exists():
        raise FileNotFoundError(f"{repo_name} directory does not exist: {repo_path}")

    res = run_command(
        ["git", "-C", repo_path.as_posix(), "diff", "--cached", "--quiet"],
        text=True,
        check=False,
    )
    if res.returncode == 0:
        return False

    try:
        run_command(
            ["git", "-C", repo_path.as_posix(), "commit", "-m", commit_message],
            text=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to commit staged changes in {repo_name}. Stderr: {e.stderr}")
        raise mark_logged(RuntimeError(f"Failed to commit staged changes in {repo_name}: {e.stderr}")) from e


def is_git_tracked(dir_path: Path) -> bool:
    """Checks if a directory is inside a Git repository."""
    # check=False is intentional: returncode == 0 directly determines git repository presence.
    res = run_command(
        ["git", "-C", dir_path.as_posix(), "rev-parse", "--git-dir"],
        text=True,
        check=False,
        suppress_output=True,
    )
    return res.returncode == 0


def get_git_toplevel(dir_path: Path) -> Path:
    """Resolves the toplevel directory of the Git repository containing ``dir_path``.

    Note: This is a pure Git lookup. Drift workspace roots are discovered via config markers
    (see ``utils.workspace_root.resolve_drift_workspace_root``), not via the Git toplevel.

    Raises:
        RuntimeError: If ``dir_path`` is not inside a Git work tree.
    """
    try:
        res = run_command(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=dir_path,
            text=True,
        )
        return Path(res.stdout.strip()).resolve()
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to resolve Git toplevel of '{dir_path}': {(e.stderr or '').strip()}") from e


def check_is_repo_work_tree_root(dir_path: Path) -> bool:
    """Returns True only if `dir_path` is itself the root of a healthy non-bare Git work tree.

    Unlike `is_git_tracked()`, this rejects bare/corrupt repositories and directories whose `.git`
    is unusable but which sit inside an enclosing repository (e.g. the workspace's own Git repo).
    """
    # check=False is intentional: bare repositories and non-repositories exit non-zero.
    res = run_command(
        ["git", "-C", dir_path.as_posix(), "rev-parse", "--show-toplevel"],
        text=True,
        check=False,
        suppress_output=True,
    )
    toplevel: str = branch(res.returncode == 0 and bool(res.stdout), lambda: res.stdout.strip(), lambda: "")
    return bool(toplevel) and Path(toplevel).resolve() == dir_path.resolve()


def is_bare_repository(dir_path: Path) -> bool:
    """Checks if the Git repository is a bare repository."""
    # check=False is intentional: inspect returncode and stdout to identify bare repo state.
    res = run_command(
        ["git", "-C", dir_path.as_posix(), "rev-parse", "--is-bare-repository"],
        text=True,
        check=False,
        suppress_output=True,
    )
    return res.returncode == 0 and res.stdout.strip() == "true"


def is_detached_head(dir_path: Path) -> bool:
    """Checks if the Git repository is in a detached HEAD state."""
    # check=False is intentional: symbolic-ref exits with non-zero when HEAD is detached.
    res = run_command(
        ["git", "-C", dir_path.as_posix(), "symbolic-ref", "-q", "HEAD"],
        text=True,
        check=False,
        suppress_output=True,
    )
    return res.returncode != 0


def is_merge_or_rebase_in_progress(dir_path: Path) -> bool:
    """Checks if a merge or rebase operation is currently in progress."""
    # check=False is intentional: non-zero returncode indicates git-dir resolution failed.
    res = run_command(
        ["git", "-C", dir_path.as_posix(), "rev-parse", "--git-dir"],
        text=True,
        check=False,
        suppress_output=True,
    )
    if res.returncode != 0 or not res.stdout:
        return False
    git_dir = (dir_path / res.stdout.strip()).resolve()

    return (
        (git_dir / "MERGE_HEAD").exists()
        or (git_dir / "rebase-merge").exists()
        or (git_dir / "rebase-apply").exists()
    )


def assert_git_repository_health(dir_path: Path) -> None:
    """Validates that the Git repository at dir_path is healthy and compatible with drift."""
    if not is_git_tracked(dir_path):
        return
    if is_bare_repository(dir_path):
        raise RuntimeError("Bare Git repositories are not supported for drift workspace.")
    if is_detached_head(dir_path):
        raise RuntimeError("Git repository is in a detached HEAD state.")
    if is_merge_or_rebase_in_progress(dir_path):
        raise RuntimeError("Git repository is currently in the middle of a merge or rebase operation.")


def configure_repo_git_user(
    repo_path: Path,
    user_name: Optional[str] = None,
    user_email: Optional[str] = None,
) -> None:
    """Configures git user.name and/or user.email locally in a repository.

    Applies 'git config --local user.name/email' so all subsequent git operations
    in that repository use the specified identity without requiring global git config.
    Skips silently when both values are None.
    """
    if user_name:
        run_command(
            ["git", "-C", repo_path.as_posix(), "config", "user.name", user_name],
            text=True,
        )
        logger.debug(f"Configured git user.name = '{user_name}' in {repo_path}")
    if user_email:
        run_command(
            ["git", "-C", repo_path.as_posix(), "config", "user.email", user_email],
            text=True,
        )
        logger.debug(f"Configured git user.email = '{user_email}' in {repo_path}")


def check_repo_can_commit(repo_path: Path) -> Optional[str]:
    """Checks if Git user.name and user.email are configured for the repository.

    Returns None if both are configured, or an error message string describing
    the missing configuration. Does not raise exceptions or modify state.
    """
    if not repo_path.exists():
        return f"Directory does not exist: {repo_path}"

    # Check user.name
    has_env_name = bool(get_env_value(os.environ, "GIT_AUTHOR_NAME") or get_env_value(os.environ, "GIT_COMMITTER_NAME"))
    if not has_env_name:
        # check=False is intentional: missing git config returns exit code 1.
        res = run_command(
            ["git", "-C", repo_path.as_posix(), "config", "user.name"],
            text=True,
            check=False,
            suppress_output=True,
        )
        if res.returncode != 0 or not res.stdout or not res.stdout.strip():
            return (
                f"Git configuration error: 'user.name' is not configured in the repository or globally for '{repo_path}'. "
                "Please run: git config --global user.name \"Your Name\"\n"
                "Alternatively, set 'git_user_name' under [settings] in config/drift_workspace.toml "
                "and run 'drift repair' to apply it to render/ and install/ repositories."
            )

    # Check user.email
    has_env_email = bool(get_env_value(os.environ, "GIT_AUTHOR_EMAIL") or get_env_value(os.environ, "GIT_COMMITTER_EMAIL"))
    if not has_env_email:
        # check=False is intentional: missing git config returns exit code 1.
        res = run_command(
            ["git", "-C", repo_path.as_posix(), "config", "user.email"],
            text=True,
            check=False,
            suppress_output=True,
        )
        if res.returncode != 0 or not res.stdout or not res.stdout.strip():
            return (
                f"Git configuration error: 'user.email' is not configured in the repository or globally for '{repo_path}'. "
                "Please run: git config --global user.email \"you@example.com\"\n"
                "Alternatively, set 'git_user_email' under [settings] in config/drift_workspace.toml "
                "and run 'drift repair' to apply it to render/ and install/ repositories."
            )

    return None


def assert_repo_can_commit(repo_path: Path) -> None:
    """Verifies that Git user.name and user.email are configured for the repository.
    Raises a RuntimeError if either configuration is missing, preventing commit failures.
    """
    error = check_repo_can_commit(repo_path)
    if error:
        raise RuntimeError(error)


def check_repo_git_user_synced(
    repo_path: Path,
    expected_name: Optional[str] = None,
    expected_email: Optional[str] = None,
) -> Optional[str]:
    """Checks whether local git config user.name and user.email match expected workspace settings.

    Returns an error message if out of sync, or None if synchronized (or when expected values are None).
    """
    if expected_name:
        # check=False is intentional: unconfigured key returns exit code 1.
        res = run_command(
            ["git", "-C", repo_path.as_posix(), "config", "--local", "user.name"],
            text=True,
            check=False,
            suppress_output=True,
        )
        if res.returncode != 0 or res.stdout.strip() != expected_name:
            return f"Git user.name does not match workspace settings ('{expected_name}')"

    if expected_email:
        # check=False is intentional: unconfigured key returns exit code 1.
        res = run_command(
            ["git", "-C", repo_path.as_posix(), "config", "--local", "user.email"],
            text=True,
            check=False,
            suppress_output=True,
        )
        if res.returncode != 0 or res.stdout.strip() != expected_email:
            return f"Git user.email does not match workspace settings ('{expected_email}')"

    return None


def git_init_repo(dir_path: Path, name: str) -> bool:
    """Initializes a git repository at dir_path.

    Raises RuntimeError if initialization fails, returns True on success.
    """
    dir_path.mkdir(parents=True, exist_ok=True)
    try:
        run_command(
            ["git", "init"],
            cwd=dir_path,
            text=True,
        )
        return True
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"Failed to initialize {name} git repository: {e.stderr}")


def append_to_gitignore(drift_root: Path, folders_to_ignore: Sequence[str]) -> None:
    """Appends folders to .gitignore if they are not already ignored."""
    gitignore_path = drift_root / ".gitignore"
    existing_content = gitignore_path.read_text(encoding="utf-8") if gitignore_path.exists() else ""
    lines = existing_content.splitlines()
    normalized_lines = {line.strip() for line in lines if line.strip() and not line.strip().startswith("#")}

    new_ignores = [
        folder for folder in folders_to_ignore
        if folder not in normalized_lines and folder.rstrip("/") not in normalized_lines
    ]

    if new_ignores:
        with gitignore_path.open("a", encoding="utf-8") as f:
            if existing_content and not existing_content.endswith("\n"):
                f.write("\n")
            f.write("# drift workspace\n")
            for folder in new_ignores:
                f.write(f"{folder}\n")
