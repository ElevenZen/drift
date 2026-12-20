"""Read-only file inspection utilities for content comparison, hashing, and classification.

===============================================================================
Architecture & Call Chain Overview
===============================================================================

All inspection functions leave target paths untouched (note: `check_can_symlink`
creates an ephemeral `tempfile.TemporaryDirectory` once per process to probe
OS symlink privileges).

Pipeline Architecture:
    Content & Mode Comparison:
        is_mode_only_change(file1, file2, convert_line_endings)
          -> not contents_differ(file1, file2, convert_line_endings)
               -> is_binary_file() + normalize_newlines() [when convert_line_endings]
          -> and permissions_differ(file1, file2)

    Trackability Classification:
        check_is_trackable(path, base_dir)
          -> excludes is_render_only_control_path() (is_internal_lock_file +
             is_internal_render_artifact), is_temp_file(), and is_concrete_dir()

Layers (ordered bottom-up by dependency):
    Layer 1: Atomic Inspection & Classification Primitives
        - is_binary_file(file_path) -> bool: Null-byte heuristic in first 8 KB
        - file_hash(file_path) -> str: Streaming MD5 digest for change tracking
        - normalize_newlines(content, line_ending) -> bytes: LF/CRLF/PRESERVE byte conversion
        - permissions_differ(file1, file2) -> bool: POSIX mode bits (& 0o777) comparison
        - tree_files(dir_path) -> List[Path]: Recursive sorted relative file paths
        - is_temp_file(file_name_or_path) -> bool: Editor/OS temporary file pattern match
        - is_concrete_dir(path) -> bool: True iff existing concrete directory (not symlink)
        - resolve_symlink_target(path) -> Tuple[Path, bool]: Safe symlink resolve returning (target, is_broken)
        - check_symlinks_same_target(link_a, link_b) -> bool: Normalized raw readlink target equality
        - is_internal_lock_file(path, base_dir) -> bool: True iff internal `.drift/` render lockfile
        - is_internal_render_artifact(path, base_dir) -> bool: True iff `.drift/render` or entry inside it
        - is_render_only_control_path(path, base_dir) -> bool: True iff render-only control-plane artifact
        - check_can_symlink() -> bool: Cached OS/process symlink creation capability probe

    Layer 2: Composite Comparison & Trackability Predicates
        - _bytes_streams_differ(file1, file2) -> bool: Size check + 64 KB streaming byte comparison
        - contents_differ(file1, file2, convert_line_endings) -> bool:
          Byte/LF-normalized content comparison (defaults convert_line_endings=True on Windows)
        - is_mode_only_change(file1, file2, convert_line_endings) -> bool:
          True iff contents match (honoring convert_line_endings) while mode bits differ
        - check_is_trackable(path, base_dir) -> bool:
          True iff path is a trackable file or symlink for diffing and status
===============================================================================
"""

import os
import sys
import hashlib
import fnmatch
import logging
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Optional, Set, Union, List, Tuple

from ..core.constants import (
    LineEnding,
    TEMPORARY_FILE_PATTERNS,
    RENDER_LOCK_FILE_NAME,
    DRIFT_INTERNAL_DIR_NAME,
    DRIFT_INTERNAL_RENDER_DIR_NAME,
)
from .func_utils import branch
from .path_utils import check_is_absolute_path, normalize_readlink_target

logger = logging.getLogger(__name__)


def is_binary_file(file_path: Path) -> bool:
    """Detects whether a file is binary by scanning for null bytes in the first 8KB."""
    try:
        with file_path.open("rb") as f:
            chunk = f.read(8192)
            return b"\x00" in chunk
    except OSError:
        return False


def file_hash(file_path: Path) -> str:
    """Computes md5 hash of a file for efficient change tracking."""
    h = hashlib.md5()
    with file_path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def normalize_newlines(content: bytes, line_ending: LineEnding = LineEnding.LF) -> bytes:
    """Translates newlines between LF, CRLF, or PRESERVE at the byte level.

    Preserves raw encoding and special characters without Unicode decoding errors.
    """
    if line_ending == LineEnding.CRLF:
        return content.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    elif line_ending == LineEnding.LF:
        return content.replace(b"\r\n", b"\n")
    else:
        return content


def _bytes_streams_differ(file1: Path, file2: Path) -> bool:
    """Returns True if two regular files differ in size or streamed 64 KB byte chunks."""
    if file1.stat().st_size != file2.stat().st_size:
        return True
    with file1.open("rb") as f1, file2.open("rb") as f2:
        for chunk1, chunk2 in zip(iter(lambda: f1.read(65536), b""), iter(lambda: f2.read(65536), b"")):
            if chunk1 != chunk2:
                return True
    return False


def contents_differ(file1: Path, file2: Path, convert_line_endings: Optional[bool] = None) -> bool:
    """Returns True if the contents of file1 and file2 differ using stream comparison.

    Follows symlinks, raises ValueError on directories, and returns False if both paths
    are missing (or both are broken symlinks). If convert_line_endings is True (default
    on Windows), ignores LF vs CRLF line ending differences on text files.
    """
    if not file1.exists() and not file2.exists():
        return False
    if not file1.exists() or not file2.exists():
        return True
    if not file1.is_file() or not file2.is_file():
        raise ValueError("Both paths must be files for content comparison.")
    if file1.resolve() == file2.resolve():
        return False

    if convert_line_endings is None:
        convert_line_endings = (sys.platform == "win32")

    if convert_line_endings and not (is_binary_file(file1) or is_binary_file(file2)):
        # Text files: compare LF-normalized bytes
        b1 = normalize_newlines(file1.read_bytes(), line_ending=LineEnding.LF)
        b2 = normalize_newlines(file2.read_bytes(), line_ending=LineEnding.LF)
        return b1 != b2

    return _bytes_streams_differ(file1, file2)


def permissions_differ(file1: Path, file2: Path) -> bool:
    """Returns True if POSIX file permission mode bits (& 0o777) differ between file1 and file2.

    Always returns False on Windows (win32) or if either file does not exist.
    """
    if sys.platform == "win32" or not file1.exists() or not file2.exists():
        return False
    try:
        return (file1.stat().st_mode & 0o777) != (file2.stat().st_mode & 0o777)
    except Exception:
        return False


def is_mode_only_change(file1: Path, file2: Path, convert_line_endings: Optional[bool] = None) -> bool:
    """Returns True if the byte contents of file1 and file2 match, but their permission mode bits differ."""
    return not contents_differ(file1, file2, convert_line_endings=convert_line_endings) and permissions_differ(file1, file2)


def tree_files(dir_path: Path) -> List[Path]:
    """Gets all files in dir_path recursively as Path objects relative to dir_path.

    tree_files() is used only when there is no symlink and no comparison.
    Otherwise, compare_folders() is used to detect untracked files and resolve links.
    """
    if not dir_path.exists() or not dir_path.is_dir():
        return []
    return sorted(
        entry.relative_to(dir_path)
        for entry in dir_path.rglob("*")
        if entry.is_file()
    )


def is_temp_file(file_name_or_path: Union[str, Path]) -> bool:
    """Checks if a file is an editor temporary/swap/backup file or OS metadata."""
    name = Path(file_name_or_path).name
    return any(fnmatch.fnmatch(name, pattern) for pattern in TEMPORARY_FILE_PATTERNS)


def is_concrete_dir(path: Path) -> bool:
    """Read-only check returning True if the path is an existing concrete directory (not a symlink)."""
    return path.is_dir() and not path.is_symlink()


def resolve_symlink_target(path: Path) -> Tuple[Path, bool]:
    """Resolves a symlink target safely and returns (target_path, is_broken).

    For non-symlinks returns (path, False). For broken links returns (resolved_target, True);
    if resolution raises OSError or RuntimeError, returns (path, True).
    """
    if not path.is_symlink():
        return path, False
    try:
        target = path.resolve()
        # Python 3.9 on Windows falls back to returning the unresolved symlink path itself
        # for broken links (GetFinalPathNameByHandle fails). Follow os.readlink() manually
        # whenever resolve() stops on a broken symlink.
        if not target.exists() and target.is_symlink():
            seen: Set[Path] = set()
            curr = target
            while curr.is_symlink():
                if curr in seen:
                    return path, True
                seen.add(curr)
                raw_link = normalize_readlink_target(os.readlink(curr))
                next_target = branch(
                    check_is_absolute_path(raw_link),
                    lambda: raw_link,
                    lambda: curr.parent / raw_link,
                )
                curr = next_target.resolve()
            target = curr
        return target, not target.exists()
    except (OSError, RuntimeError):
        return path, True


def check_symlinks_same_target(link_a: Path, link_b: Path) -> bool:
    """Returns True when two symlinks have identical normalized raw readlink targets."""
    try:
        return normalize_readlink_target(os.readlink(link_a)) == normalize_readlink_target(os.readlink(link_b))
    except OSError:
        return False


def is_internal_lock_file(path: Path, base_dir: Optional[Path] = None) -> bool:
    """Read-only check returning True if the path represents Drift's internal render lockfile in .drift/."""
    target = (base_dir / path) if base_dir is not None else path
    return target.name == RENDER_LOCK_FILE_NAME and (
        target.parent.name == DRIFT_INTERNAL_DIR_NAME or DRIFT_INTERNAL_DIR_NAME in target.parts
    )


def is_internal_render_artifact(path: Path, base_dir: Optional[Path] = None) -> bool:
    """Read-only check returning True if the path is Drift's internal .drift/render/ directory or an entry within it."""
    target = (base_dir / path) if base_dir is not None else path
    parts = target.parts
    return (DRIFT_INTERNAL_DIR_NAME, DRIFT_INTERNAL_RENDER_DIR_NAME) in zip(parts, parts[1:])


def is_render_only_control_path(path: Path, base_dir: Optional[Path] = None) -> bool:
    """Read-only check returning True if the path is a render-only control-plane artifact (.drift/render_lock.json or .drift/render/)."""
    return is_internal_lock_file(path, base_dir=base_dir) or is_internal_render_artifact(path, base_dir=base_dir)


def check_is_trackable(
    path: Path,
    base_dir: Optional[Path] = None,
) -> bool:
    """Read-only predicate determining if an entry is a valid trackable file or symlink for diffing and status.

    Returns False if the entry matches render-only internal artifacts (.drift/render_lock.json
    or .drift/render/), temporary file patterns, or if it is a concrete directory (not a symlink).
    """
    target = (base_dir / path) if base_dir is not None else path
    if is_render_only_control_path(target) or is_temp_file(target):
        return False
    return not is_concrete_dir(target)


@lru_cache(maxsize=1)
def check_can_symlink() -> bool:
    """Checks whether the current process and platform have privileges to create symbolic links."""
    with tempfile.TemporaryDirectory() as td:
        src = Path(td) / "src"
        dst = Path(td) / "dst"
        src.write_text("x", encoding="utf-8")
        try:
            dst.symlink_to(src)
            return True
        except (OSError, NotImplementedError):
            return False

