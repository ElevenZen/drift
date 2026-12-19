"""Path helpers for 3-state validation, expansion, dot-prefix encoding, and relative path computation.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Most functions in this module are pure operations on path representations.
Exceptions that query host environment or filesystem metadata:
  - `expand_path`: reads `os.environ` and `Path.home()` / `Path.expanduser()`
    for `~`, `$VAR`, and Windows `%VAR%` expansion.
  - `relative_path_between` and `compute_relative_symlink_target`: call
    `Path.resolve()` to canonicalize symlinks and relative segments before
    computing relative paths.

Pipeline Architecture:
    3-State Path Taxonomy:
        State 1 (Strictly Relative)  -> check_is_relative_path(path)
                                        -> check_is_confined_relative_path(path, allow_dot)
                                        -> encode_dot_prefix / decode_dot_prefix
        State 2 (Partially Anchored) -> check_is_partially_anchored_path(path) [always rejected]
        State 3 (Strictly Absolute)  -> check_is_absolute_path(path)
        Hybrid Resolution            -> resolve_hybrid_path(path, base_dir, field_desc, error_cls)

    Relative Display & Symlink Targets:
        to_relative_posix(path, base_dir) -> to_relative_path(path, base_dir) -> is_relative_to()
        compute_relative_symlink_target(source_path, link_parent_dir)
          -> .resolve() + cross-drive guard -> relative_path_between()

Layers (ordered bottom-up by dependency):
    Layer 1: Formatting, 3-State Classification & Containment Predicates
        - COMMON_WINDOWS_PATH_ENVS: Lazy fallback mapping for Windows `%VAR%` expansion
        - as_posix(path) -> str: Converts Path, PurePath, or str to POSIX string
        - as_windows(path) -> str: Converts Path, PurePath, or str to Windows backslash string
        - check_has_path_separator(token) -> bool: True iff token contains `/` or `\\`
        - check_is_relative_path(path) -> bool: State 1 (no drive or root anchor)
        - check_is_partially_anchored_path(path) -> bool: State 2 (anchored but not absolute)
        - check_is_absolute_path(path) -> bool: State 3 (real absolute path)
        - is_relative_to(path, other) -> bool: Polyfill for Path.is_relative_to (Python < 3.9)
        - rebase_path(path, old_base, new_base) -> Optional[Path]: Rebases path prefix

    Layer 2: Expansion, Confinement, Dot-Prefix & Relative Path Composition
        - expand_path(path_input) -> Path: Expands `~`, `$VAR`, and Windows `%VAR%`
        - check_is_confined_relative_path(path, allow_dot) -> bool:
          True iff strictly relative and does not traverse upward via `..` (nor `.` if allow_dot=False)
        - resolve_hybrid_path(path, base_dir, field_desc, error_cls) -> Path:
          Rejects State 2; returns State 3 as-is or joins State 1 onto base_dir
        - encode_dot_prefix(relative_path) -> Path: `dot-config` -> `.config`
        - decode_dot_prefix(relative_path) -> Path: `.config` -> `dot-config`
        - to_relative_path(path, base_dir) -> Path: Relative Path if inside base_dir, else path
        - to_relative_posix(path, base_dir) -> str: POSIX string of to_relative_path(path, base_dir)
        - relative_path_between(from_dir, to_path) -> Path:
          Calls .resolve() on both paths and computes relative traversal path

    Layer 3: Symlink Target Computation
        - normalize_readlink_target(raw) -> Path: Strips Windows extended-length prefixes (`\\\\?\\UNC\\`, `\\\\?\\`)
        - compute_relative_symlink_target(source_path, link_parent_dir) -> Path:
          Calls .resolve() on both paths and delegates to relative_path_between with cross-drive fallback
===============================================================================
"""

import os
import posixpath
import sys
import re
from pathlib import Path, PurePath, PureWindowsPath
from typing import Optional, Type, Union

from .func_utils import branch


COMMON_WINDOWS_PATH_ENVS = {
    "USERPROFILE": lambda: rf"{Path.home()}",
    "APPDATA": lambda: rf"{Path.home()}\AppData\Roaming",
    "LOCALAPPDATA": lambda: rf"{Path.home()}\AppData\Local",
    "PROGRAMDATA": lambda: r"C:\ProgramData",
    "HOMEDRIVE": lambda: Path.home().drive or "C:",
    "HOMEPATH": lambda: (
        rf"\{Path.home().relative_to(Path.home().anchor)}"
        if Path.home().drive
        else rf"{Path.home()}"
    ),
    "TEMP": lambda: rf"{Path.home()}\AppData\Local\Temp",
    "TMP": lambda: rf"{Path.home()}\AppData\Local\Temp",
    "SYSTEMROOT": lambda: r"C:\Windows",
    "WINDIR": lambda: r"C:\Windows",
    "ALLUSERSPROFILE": lambda: r"C:\ProgramData",
    "PROGRAMFILES": lambda: r"C:\Program Files",
    "PROGRAMFILES(X86)": lambda: r"C:\Program Files (x86)",
}


def as_posix(path: Union[str, PurePath]) -> str:
    """Converts a Path, PurePath, or string into a POSIX path string."""
    if isinstance(path, PurePath):
        return path.as_posix()
    return str(path)


def as_windows(path: Union[str, PurePath]) -> str:
    """Converts a Path, PurePath, or string into a Windows backslash path string."""
    return os.fspath(PureWindowsPath(as_posix(path)))


def expand_path(path_input: Union[str, Path]) -> Path:
    """Expands '~', Windows-style '%VAR%', and standard '$VAR' in path inputs."""
    raw = as_posix(path_input).strip()
    if not raw:
        return Path(".")

    # 1. Expand %VAR% syntax ONLY on Windows
    if sys.platform == "win32" and "%" in raw:
        from .env_utils import get_env_value

        def replace_win_env(match: re.Match) -> str:
            var_name = match.group(1)
            resolved = get_env_value(os.environ, var_name, case_insensitive=True)
            if resolved is not None:
                return resolved
            var_upper = var_name.upper()
            if var_upper in COMMON_WINDOWS_PATH_ENVS:
                return COMMON_WINDOWS_PATH_ENVS[var_upper]()
            return f"%{var_name}%"

        raw = re.sub(r"%([A-Za-z0-9_()]+)%", replace_win_env, raw)

    # 2. Expand $VAR / ${VAR} syntax
    raw = posixpath.expandvars(raw)

    # 3. Normalize backslashes to forward slashes for cross-platform consistency
    if sys.platform == "win32" and "\\" in raw:
        raw = raw.replace("\\", "/")

    # 4. Expand ~ or ~/ at beginning of path cleanly across platforms
    if raw == "~":
        return Path.home()
    if raw.startswith("~/"):
        subpath = raw[2:].lstrip("/")
        parts = [p for p in subpath.split("/") if p]
        return Path.home().joinpath(*parts)

    # 5. Final expanduser call to ensure clean Path conversion
    return Path(raw).expanduser()


def check_has_path_separator(token: str) -> bool:
    """Returns True if token contains a POSIX ('/') or Windows ('\\') path separator."""
    return "/" in token or "\\" in token


def check_is_relative_path(path: PurePath) -> bool:
    """Returns True if path is strictly relative (State 1: has neither drive nor root anchor)."""
    return not path.anchor


def check_is_partially_anchored_path(path: PurePath) -> bool:
    """Returns True if path has a drive or root anchor without being a full absolute path (State 2 on Windows)."""
    return bool(path.anchor) and not path.is_absolute()


def check_is_absolute_path(path: PurePath) -> bool:
    """Returns True if path is a real absolute path (State 3: root on POSIX, drive/UNC + root on Windows)."""
    return path.is_absolute()


def check_is_confined_relative_path(path: PurePath, allow_dot: bool = True) -> bool:
    """Returns True if `path` is strictly relative across both POSIX and Windows (State 1,
    with no leading `/`, `\\`, or Windows drive anchor) and does not escape upward via `..`
    (nor collapse to `.` when `allow_dot=False`).
    """
    if not check_is_relative_path(path):
        return False
    raw = as_posix(path)
    if not check_is_relative_path(PureWindowsPath(raw)):
        return False
    norm = posixpath.normpath(raw.replace("\\", "/"))
    if norm == ".." or norm.startswith(("../", "/")):
        return False
    return allow_dot or norm not in ("", ".")


def resolve_hybrid_path(
    path: Path,
    base_dir: Path,
    field_desc: str = "path",
    error_cls: Type[Exception] = ValueError,
) -> Path:
    """Resolves a 3-state hybrid path: returns path if strictly absolute, joins onto base_dir if relative,
    or raises error_cls if partially anchored (State 2 on Windows).
    """
    if check_is_partially_anchored_path(path):
        raise error_cls(
            f"{field_desc} '{path.as_posix()}' must be a relative or valid absolute path."
        )
    return branch(check_is_absolute_path(path), lambda: path, lambda: base_dir / path)


def is_relative_to(path: Path, other: Path) -> bool:
    """Robust fallback implementation of Path.is_relative_to for Python < 3.9."""
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def encode_dot_prefix(relative_path: Path) -> Path:
    """Converts 'dot-' prefixes in path segments to leading dots ('.').

    Does not translate 'dot-' or 'dot-.' segments (only segments with suffix after 'dot-').
    """
    assert check_is_relative_path(relative_path), (
        f"encode_dot_prefix expects a strictly relative path without anchor, got '{relative_path.as_posix()}'."
    )
    translated_parts = ["." + p[4:]
                        if p.startswith("dot-") and p not in ("dot-", "dot-.") else p
                        for p in relative_path.parts]
    assert len(translated_parts) == len(relative_path.parts), "Translation should not change the number of path segments."
    return Path(*translated_parts)


def decode_dot_prefix(relative_path: Path) -> Path:
    """Converts leading dots ('.') in path segments to 'dot-', the inverse of encode_dot_prefix().

    Does not translate '.' and '..' segments.
    """
    assert check_is_relative_path(relative_path), (
        f"decode_dot_prefix expects a strictly relative path without anchor, got '{relative_path.as_posix()}'."
    )
    translated_parts = ["dot-" + p[1:]
                        if p.startswith(".") and p not in (".", "..") else p
                        for p in relative_path.parts]
    assert len(translated_parts) == len(relative_path.parts), "Reverse translation should not change the number of path segments."
    return Path(*translated_parts)


def relative_path_between(from_dir: Path, to_path: Path) -> Path:
    """Computes the relative path from from_dir to to_path using only Path objects."""
    abs_from = from_dir.resolve()
    abs_to = to_path.resolve()

    from_parts = abs_from.parts
    to_parts = abs_to.parts

    common_idx = 0
    while common_idx < len(from_parts) and common_idx < len(to_parts) and from_parts[common_idx] == to_parts[common_idx]:
        common_idx += 1

    ups = [".."] * (len(from_parts) - common_idx)
    downs = list(to_parts[common_idx:])

    return Path(*ups).joinpath(*downs)


def normalize_readlink_target(raw: str) -> Path:
    """Strips Windows extended-length prefixes (`\\\\?\\UNC\\`, `\\\\?\\`) from os.readlink() output."""
    cleaned = branch(
        sys.platform == "win32" and raw.startswith("\\\\?\\UNC\\"),
        lambda: "\\\\" + raw[8:],
        sys.platform == "win32" and raw.startswith("\\\\?\\"),
        lambda: raw[4:],
        lambda: raw,
    )
    return Path(cleaned)


def compute_relative_symlink_target(source_path: Path, link_parent_dir: Path) -> Path:
    """Computes the relative symlink target path pointing from link_parent_dir to source_path.

    Resolves link_parent_dir to its physical path to handle external directory symlinks safely.
    If source and destination reside on distinct drives/roots where a relative path
    cannot be constructed (e.g. cross-drive on Windows), gracefully falls back to an
    absolute canonical path.
    """
    resolved_parent = link_parent_dir.resolve()
    resolved_source = source_path.resolve()

    # Cross-drive on Windows (e.g. C: vs D:) cannot be expressed relatively
    if resolved_parent.drive != resolved_source.drive:
        return resolved_source

    try:
        rel = relative_path_between(resolved_parent, resolved_source)
        if rel == Path():
            return resolved_source
        return rel
    except Exception:
        return resolved_source


def to_relative_path(path: Path, base_dir: Path) -> Path:
    """Returns a relative Path if path is relative to base_dir, else the path itself."""
    return path.relative_to(base_dir) if is_relative_to(path, base_dir) else path


def to_relative_posix(path: Path, base_dir: Path) -> str:
    """Returns a relative POSIX path string if path is relative to base_dir, else the path as POSIX."""
    return to_relative_path(path, base_dir).as_posix()


def rebase_path(path: Optional[Path], old_base: Path, new_base: Path) -> Optional[Path]:
    """Rebases a path from an old directory prefix to a new directory prefix.

    If path is None or does not share old_base as prefix, returns path unmodified.
    """
    if path is None:
        return None
    try:
        rel = path.relative_to(old_base)
        return new_base / rel
    except ValueError:
        return path




