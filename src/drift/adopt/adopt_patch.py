"""Unified Patch Generation, Parsing, Conflict Probing, and Application Engine (Layer 1b).

===============================================================================
Architecture & Call Chain Overview
===============================================================================

Pipeline Architecture:
    0. Git-Compatible Source Text I/O (Shared by Planning, Probing & Application):
        split_text_lines(text) / read_source_text(src_file) [Layer 0]
            - Splits only on '\\r\\n' / '\\n' / '\\r' (never '\\f', '\\v', '\\x85', '\\u2028', ...)
            - Decodes UTF-8 losslessly (decode_source_bytes, surrogateescape) and rejects binary (NUL) files
            -> Returns SourceText(lines, has_eof_newline, dominant line_ending)
        write_source_lines(src_file, lines, eof_newline, line_ending) [Layer 0]
            - Joins via _join_lines_with_eof_newline and writes atomically via file_ops.write_file
        sanitize_display_text(text) [Layer 0]
            - Replaces surrogate escapes with U+FFFD for printable previews

    1. Raw Unified Diff Extraction (Planning Stage):
        - Tracked Modifications & Renames in install/:
            generate_install_git_patch(install_base, pkg_rel_path, old_rel_path) [Layer 1]
                - Executes 'git -C <install_base> diff HEAD -- <paths>'
                -> Returns raw unified diff string
        - Untracked Additions Promoted to Modifications:
            generate_source_to_install_patch(src_file, install_file) [Layer 1]
                - Executes 'git diff --no-index -- <src_file> <install_file>' (exit code 0 or 1)
                -> Returns raw unified diff string

    2. Pure Unified Diff Parsing into CleanPatchHunks (Planning Stage):
        parse_unified_patch_hunks(patch_content) [Layer 2]
            - Early Exit Guard (_has_hunk_headers): returns () if no '@@' hunk headers exist
            - Line-by-Line Hunk Accumulation (reduce over _step_parse_hunk_line):
                * Ignores pre-hunk Git headers ('diff --git', 'index', '---', '+++')
                * Parses '@@ -old_start,old_count +new_start,new_count @@' headers into _RawHunk accumulators
                * Collects newline-stripped ' ', '-', and '+' body lines into (old_lines, new_lines)
                * Tracks '\\ No newline at end of file' into (old_eof_newline, new_eof_newline) based on last_op
                * Raises ValueError on malformed '@@' headers or unrecognized hunk body prefixes
            - Header Line Count Validation (_RawHunk.is_count_valid):
                * Raises ValueError if len(old_lines) != old_count or len(new_lines) != new_count
            - 0-Based Slice Bound Resolution (_resolve_hunk_target_bounds):
                * Converts 1-based unified diff coordinates into 0-based [t_start, t_end) slices
                  (offset = 0 for pure insertions old_count == 0; offset = 1 for old_count > 0)
            -> Returns Tuple[CleanPatchHunk, ...]

    3. Pure-Python Dry-Run Conflict Probing (Planning & Execution Stages):
        check_patch_conflicts(src_file, patch_content) [Layer 3]
            - Returns True immediately if patch_content.conflict_clusters is non-empty or
              (patch_content.has_conflict and not patch_content.clean_hunks)
            - _check_patch_hunks_conflict(src_file, clean_hunks):
                * Reads src_file via read_source_text (missing/unreadable/binary -> conflict)
                * Probes every hunk via _check_hunk_matches(src_lines, hunk, src_has_eof_nl):
                    - _check_hunk_valid: verifies 0 <= t_start <= t_end and len(old_lines) == t_end - t_start
                    - Verifies src_lines[t_start:t_end] == old_lines
                    - When hunk touches EOF and is_old_eof_nl_valid, verifies src_has_eof_nl == old_eof_newline
            -> Returns bool (True if any hunk conflicts)

    4. Two-Step Pure-Python Patch Application (Execution Stage):
        apply_source_patch(src_file, patch_content, accept_conflicts) [Layer 4]
            - Guard: returns False if patch_content.has_conflict and not patch_content.has_changes
            - Templated Two-Step Path (when patch_content.conflict_clusters is non-empty):
                * Safeguard: raises SafeguardError if _check_patch_hunks_conflict(src_file, clean_hunks)
                  is True (Step 2 coordinates require Step 1 to apply cleanly)
                * Returns False if not accept_conflicts
                * Step 1 (T -> T_clean): _apply_step1_clean_hunks(src_file, clean_hunks, accept_conflicts=False)
                * Step 2 (T_clean -> T_merged): _apply_step2_conflict_clusters(src_file, conflict_clusters)
                    - Splices diff3 blocks ('<<<<<<< ', '||||||| ', '=======', '>>>>>>> ') via
                      splice_conflict_clusters_diff3 -> _format_conflict_cluster_diff3
                    - Writes via write_source_lines (preserving dominant line ending; OSError -> False)
            - Static Single-Step Path (when patch_content.conflict_clusters is empty):
                * Step 1: _apply_step1_clean_hunks(src_file, clean_hunks, accept_conflicts=accept_conflicts)
                    - Applies CleanPatchHunks in reverse order via _apply_hunk_to_lines:
                        * Clean match (_check_hunk_matches) -> replaces [t_start, t_end) with new_lines
                        * Mismatch with accept_conflicts=False -> raises ValueError (aborts with False)
                        * Mismatch with accept_conflicts=True -> splices 2-way conflict markers
                          ('<<<<<<< ', '=======', '>>>>>>> ') via _format_hunk_2way_conflict
                          (trimming shared prefix/suffix context via _common_context_prefix_len)
                    - Resolves output EOF newline via _resolve_step1_eof_newline and writes via
                      write_source_lines (preserving dominant line ending; OSError -> False)
            -> Returns bool (True if applied and written)

-------------------------------------------------------------------------------
Layers (ordered bottom-up by dependency):
    Layer 0: Git-Compatible Source Text I/O
        SourceText
        split_text_lines
        decode_source_bytes
        sanitize_display_text
        read_source_text
        _join_lines_with_eof_newline
        write_source_lines
    Layer 1: Raw Unified Diff Extraction
        generate_install_git_patch
        generate_source_to_install_patch
    Layer 2: Pure Unified Diff Hunk Parser
        _RawHunk
        _has_hunk_headers
        _step_parse_hunk_line
        _resolve_hunk_target_bounds
        parse_unified_patch_hunks
    Layer 3: Pure-Python Hunk Validation & Conflict Probing
        _check_hunk_valid
        _check_hunk_matches
        _check_patch_hunks_conflict
        check_patch_conflicts
    Layer 4: Two-Step Patch & Conflict-Marker Application Engine
        _common_context_prefix_len
        _format_hunk_2way_conflict
        _apply_hunk_to_lines
        _resolve_step1_eof_newline
        _apply_step1_clean_hunks
        _format_conflict_cluster_diff3
        splice_conflict_clusters_diff3
        _apply_step2_conflict_clusters
        apply_source_patch
===============================================================================
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from functools import reduce
from itertools import starmap
import logging
from pathlib import Path
import re
import subprocess
from typing import List, Optional, Sequence, Tuple

from ..core.exceptions import SafeguardError
from ..models.adopt_models import AdoptPatch, CleanPatchHunk, ConflictCluster
from ..utils.file_ops import write_file
from ..utils.func_utils import SpliceSpan, branch, choose, splice_spans

logger = logging.getLogger(__name__)

_UNIFIED_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
# Git-compatible line breaks only: unlike `str.splitlines()`, never split on `\f`, `\v`,
# `\x1c`-`\x1e`, `\x85`, `\u2028`, or `\u2029`, which would drift line indices against `@@` hunks.
_LINE_BREAK_RE = re.compile(r"\r\n|\n|\r")
# Lossless byte <-> str round-trip for non-UTF-8 source bytes (undecodable bytes become lone surrogates).
_SOURCE_TEXT_ERRORS = "surrogateescape"


@dataclass(frozen=True)
class SourceText:
    """Newline-stripped lines of a text file plus its trailing-newline state and dominant line ending."""
    lines: Tuple[str, ...]
    has_eof_newline: bool
    line_ending: str = "\n"


def split_text_lines(text: str) -> SourceText:
    """Splits `text` only on `\\r\\n`, `\\n`, or `\\r`, recording EOF-newline state and the dominant line ending."""
    if not text:
        return SourceText(lines=(), has_eof_newline=False)
    parts = _LINE_BREAK_RE.split(text)
    has_eof_newline = parts[-1] == ""
    ending_counts = Counter(_LINE_BREAK_RE.findall(text))
    return SourceText(
        lines=tuple(choose(has_eof_newline, parts[:-1], parts)),
        has_eof_newline=has_eof_newline,
        line_ending=branch(
            bool(ending_counts),
            lambda: ending_counts.most_common(1)[0][0],
            lambda: "\n",
        ),
    )


def decode_source_bytes(raw: bytes) -> str:
    """Decodes source file bytes as UTF-8, preserving undecodable bytes losslessly via surrogate escapes."""
    return raw.decode("utf-8", errors=_SOURCE_TEXT_ERRORS)


def sanitize_display_text(text: str) -> str:
    """Replaces lone surrogate escapes with U+FFFD so preview text is always printable."""
    return text.encode("utf-8", errors=_SOURCE_TEXT_ERRORS).decode("utf-8", errors="replace")


def read_source_text(src_file: Path) -> Optional[SourceText]:
    """Reads a regular text file into `SourceText`, returning `None` if missing, unreadable, or binary (NUL bytes)."""
    if not src_file.is_file():
        return None
    try:
        raw = src_file.read_bytes()
    except OSError:
        return None
    return branch(
        b"\x00" in raw,
        lambda: None,
        lambda: split_text_lines(decode_source_bytes(raw)),
    )


def _join_lines_with_eof_newline(
    lines: Sequence[str],
    eof_newline: bool,
    line_ending: str = "\n",
) -> str:
    """Joins newline-stripped `lines` with `line_ending`, appending one more when `eof_newline` is True."""
    return choose(
        bool(lines),
        line_ending.join(lines) + choose(eof_newline, line_ending, ""),
        "",
    )


def write_source_lines(
    src_file: Path,
    lines: Sequence[str],
    eof_newline: bool,
    line_ending: str,
) -> bool:
    """Atomically writes newline-stripped `lines` joined by `line_ending`, returning `False` on `OSError`.

    A symlinked `src_file` is written through to its resolved target (never replaced by a regular file).
    """
    out_text = _join_lines_with_eof_newline(lines, eof_newline, line_ending)
    target_file = branch(src_file.is_symlink(), src_file.resolve, lambda: src_file)
    try:
        write_file(target_file, out_text.encode("utf-8", errors=_SOURCE_TEXT_ERRORS))
        return True
    except OSError as exc:
        logger.error(f"Failed to write patched file '{src_file.as_posix()}': {exc}")
        return False


@dataclass(frozen=True)
class _RawHunk:
    """Intermediate accumulator for a single unified diff hunk during line-by-line parsing."""
    old_start: int
    old_count: int
    new_count: int
    old_lines: Tuple[str, ...] = ()
    new_lines: Tuple[str, ...] = ()
    old_eof_newline: bool = True
    new_eof_newline: bool = True
    last_op: str = ""

    @property
    def is_count_valid(self) -> bool:
        """True when collected old/new line counts match the '@@ -old_s,old_c +new_s,new_c @@' header."""
        return len(self.old_lines) == self.old_count and len(self.new_lines) == self.new_count


def _has_hunk_headers(patch_text: str) -> bool:
    """Returns True if a raw unified diff string contains at least one '@@' hunk header."""
    return any(line.startswith("@@") for line in split_text_lines(patch_text).lines)


def generate_install_git_patch(
    install_base: Path,
    pkg_rel_path: Path,
    old_rel_path: Optional[Path] = None,
) -> str:
    """Generates the raw unified Git diff patch against HEAD for a drifted file in install/."""
    path_args = [
        *(
            [old_rel_path.as_posix()]
            if old_rel_path is not None
            else []
        ),
        pkg_rel_path.as_posix(),
    ]
    cmd = ["git", "-C", install_base.as_posix(), "diff", "HEAD", "--", *path_args]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors=_SOURCE_TEXT_ERRORS,
        check=True,
    )
    return res.stdout


def generate_source_to_install_patch(
    src_file: Path,
    install_file: Path,
) -> str:
    """Generates a unified diff directly from src_file to install_file via 'git diff --no-index'.

    Used when an untracked/newly added file in install/ (not in install/ HEAD) is promoted
    to a modification because a matching static file already exists at src_file.
    """
    cmd = [
        "git",
        "diff",
        "--no-index",
        "--",
        src_file.as_posix(),
        install_file.as_posix(),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors=_SOURCE_TEXT_ERRORS,
        check=False,
    )
    if res.returncode not in (0, 1):
        raise subprocess.CalledProcessError(
            res.returncode, cmd, output=res.stdout, stderr=res.stderr
        )
    return res.stdout


def _step_parse_hunk_line(
    state: Tuple[List[_RawHunk], Optional[_RawHunk]],
    line: str,
) -> Tuple[List[_RawHunk], Optional[_RawHunk]]:
    """Pure reducer step accumulating unified diff hunks from newline-stripped lines (`split_text_lines`).

    Pre-hunk Git headers ('diff --git', 'index', '---', '+++') are ignored while `cur` is None.
    Once inside a hunk ('@@ ... @@'), each newline-stripped `line` must start with:
      - ' ': unchanged context line (appends `line[1:]` to both `old_lines` and `new_lines`)
      - '-': removed line (appends `line[1:]` to `old_lines`)
      - '+': added line (appends `line[1:]` to `new_lines`)
      - '\\': diff metadata comment (e.g. '\\ No newline at end of file', sets `old_eof_newline=False`
              when following '-' or ' ', and sets `new_eof_newline=False` when following '+' or ' ')
    Any other line inside a hunk indicates a malformed patch and raises ValueError.
    """
    hunks, cur = state
    if line.startswith("@@"):
        m = _UNIFIED_HUNK_HEADER_RE.match(line)
        if m is None:
            raise ValueError(f"Malformed unified diff hunk header: {line!r}")
        old_start = int(m.group(1))
        # In unified diffs, an omitted ',count' in '@@ -l +l @@' implies a line count of 1
        old_count = choose(m.group(2) is not None, int(m.group(2) or "0"), 1)
        new_count = choose(m.group(4) is not None, int(m.group(4) or "0"), 1)
        return (
            [*hunks, *(choose(cur is not None, [cur], []))],
            _RawHunk(old_start=old_start, old_count=old_count, new_count=new_count),
        )
    if cur is None:
        return state
    if line.startswith(" "):
        return (
            hunks,
            replace(
                cur,
                old_lines=(*cur.old_lines, line[1:]),
                new_lines=(*cur.new_lines, line[1:]),
                last_op=" ",
            ),
        )
    if line.startswith("-"):
        return (
            hunks,
            replace(cur, old_lines=(*cur.old_lines, line[1:]), last_op="-"),
        )
    if line.startswith("+"):
        return (
            hunks,
            replace(cur, new_lines=(*cur.new_lines, line[1:]), last_op="+"),
        )
    if line.startswith("\\"):
        next_old_eof = choose(cur.last_op in ("-", " "), False, cur.old_eof_newline)
        next_new_eof = choose(cur.last_op in ("+", " "), False, cur.new_eof_newline)
        return (
            hunks,
            replace(
                cur,
                old_eof_newline=next_old_eof,
                new_eof_newline=next_new_eof,
                last_op="\\",
            ),
        )
    raise ValueError(f"Malformed unified diff line inside hunk: {line!r}")


def _resolve_hunk_target_bounds(old_start: int, old_count: int) -> Tuple[int, int]:
    """Computes the 0-based [start_idx, end_idx) slice bounds for a unified diff hunk.

    In GNU unified diff format:
    - Deletion or replacement (`old_count > 0`): `@@ -k,c +... @@` starts *at* 1-based
      line `k`, which maps to 0-based index `k - 1` (offset = 1).
    - Pure insertion (`old_count == 0`): `@@ -k,0 +... @@` inserts *after* 1-based
      line `k` (or at the start of an empty file when `k == 0`), which maps to
      0-based slice `[k, k)` (offset = 0).
    """
    start_idx = choose(old_count == 0, max(0, old_start), max(0, old_start - 1))
    return (start_idx, start_idx + old_count)


def parse_unified_patch_hunks(
    patch_content: str,
) -> Tuple[CleanPatchHunk, ...]:
    """Pure parser converting a unified diff string into a tuple of 0-based `CleanPatchHunk` instances.

    - Returns `()` when `patch_content` has no `'@@'` hunk headers (e.g., empty diff,
      mode-only change, or 100% similarity rename).
    - Raises `ValueError` when `patch_content` contains malformed `'@@'` headers,
      unrecognized hunk body prefixes, or mismatched line counts.
    """
    if not _has_hunk_headers(patch_content):
        return ()
    # Parse the unified diff into a list of raw hunks, each represented as a tuple
    initial_state: Tuple[List[_RawHunk], Optional[_RawHunk]] = ([], None)
    raw_hunks, last_hunk = reduce(
        _step_parse_hunk_line, split_text_lines(patch_content).lines, initial_state
    )
    all_hunks = [*raw_hunks, *(choose(last_hunk is not None, [last_hunk], []))]
    if not all_hunks or any(not h.is_count_valid for h in all_hunks):
        raise ValueError("Malformed unified diff: hunk line counts do not match '@@' header.")

    # Convert each raw hunk into a CleanPatchHunk with 0-based [t_start, t_end) slice bounds
    t_ranges = map(
        lambda raw_hunk: _resolve_hunk_target_bounds(raw_hunk.old_start, raw_hunk.old_count),
        all_hunks,
    )
    return tuple(starmap(
        lambda raw_hunk, t_rng: CleanPatchHunk(
            t_start=t_rng[0],
            t_end=t_rng[1],
            old_lines=raw_hunk.old_lines,
            new_lines=raw_hunk.new_lines,
            old_eof_newline=raw_hunk.old_eof_newline,
            new_eof_newline=raw_hunk.new_eof_newline,
        ),
        zip(all_hunks, t_ranges),
    ))


def _check_hunk_valid(hunk: CleanPatchHunk) -> bool:
    """Checks the structural slice invariant (`0 <= t_start <= t_end` and `len(old_lines) == t_end - t_start`)."""
    return (
        0 <= hunk.t_start <= hunk.t_end
        and len(hunk.old_lines) == hunk.t_end - hunk.t_start
    )


def _check_hunk_matches(
    src_lines: Sequence[str],
    hunk: CleanPatchHunk,
    src_has_eof_nl: bool = True,
) -> bool:
    """Checks whether a single `CleanPatchHunk` matches newline-stripped `src_lines` at `[t_start, t_end)`."""
    if not _check_hunk_valid(hunk):
        return False
    hunk_at_eof = hunk.t_end == len(src_lines)
    eof_nl_matches = choose(
        hunk.is_old_eof_nl_valid and hunk_at_eof,
        src_has_eof_nl == hunk.old_eof_newline,
        True,
    )
    return (
        eof_nl_matches
        and hunk.t_end <= len(src_lines)
        and list(src_lines[hunk.t_start : hunk.t_end]) == list(hunk.old_lines)
    )


def _check_patch_hunks_conflict(
    src_file: Path,
    clean_hunks: Sequence[CleanPatchHunk],
) -> bool:
    """Pure-Python conflict probe for a sequence of `CleanPatchHunk`s against `src_file`."""
    if not clean_hunks:
        return False
    src_text = read_source_text(src_file)
    if src_text is None:
        return True
    return any(
        not _check_hunk_matches(src_text.lines, hunk, src_has_eof_nl=src_text.has_eof_newline)
        for hunk in clean_hunks
    )


def check_patch_conflicts(
    src_file: Path,
    patch_content: AdoptPatch,
) -> bool:
    """Determines whether applying `patch_content` to `src_file` has any conflicts.

    Returns `True` immediately if `patch_content.conflict_clusters` is non-empty, or if
    `patch_content.has_conflict` is set without any `clean_hunks` to probe; otherwise probes
    `patch_content.clean_hunks` in pure Python against `src_file` (missing, unreadable, or
    binary files always conflict).
    """
    if patch_content.conflict_clusters or (
        patch_content.has_conflict and not patch_content.clean_hunks
    ):
        return True
    return _check_patch_hunks_conflict(src_file, patch_content.clean_hunks)


def _common_context_prefix_len(
    a: Sequence[str],
    b: Sequence[str],
    c: Sequence[str],
) -> int:
    """Counts leading lines that are identical across all three line sequences."""
    limit = min(len(a), len(b), len(c))
    mismatches = [i for i in range(limit) if not (a[i] == b[i] == c[i])]
    return choose(bool(mismatches), mismatches[0], limit)


def _format_hunk_2way_conflict(
    actual_slice: Sequence[str],
    h_old: Sequence[str],
    h_new: Sequence[str],
) -> List[str]:
    """Formats a mismatched static-file hunk into newline-stripped 2-way conflict marker lines
    (`<<<<<<< `, `=======`, `>>>>>>> `), preserving any unchanged leading or trailing context lines.
    """
    prefix_len = _common_context_prefix_len(actual_slice, h_old, h_new)
    suffix_len = _common_context_prefix_len(
        list(reversed(actual_slice[prefix_len:])),
        list(reversed(h_old[prefix_len:])),
        list(reversed(h_new[prefix_len:])),
    )
    actual_end = len(actual_slice) - suffix_len
    new_end = len(h_new) - suffix_len
    prefix_lines = actual_slice[:prefix_len]
    suffix_lines = actual_slice[actual_end:]
    actual_core = actual_slice[prefix_len:actual_end]
    new_core = h_new[prefix_len:new_end]
    return [
        *prefix_lines,
        "<<<<<<< ",
        *actual_core,
        "=======",
        *new_core,
        ">>>>>>> ",
        *suffix_lines,
    ]


def _apply_hunk_to_lines(
    lines: List[str],
    hunk: CleanPatchHunk,
    accept_conflicts: bool,
    src_has_eof_nl: bool = True,
) -> List[str]:
    """Applies a single `CleanPatchHunk` to newline-stripped `lines` at `[t_start, t_end)`.

    When the hunk matches `lines`, replaces `[t_start, t_end)` with `hunk.new_lines`.
    When the hunk mismatches and `accept_conflicts=True`, replaces `[t_start, t_end)`
    with a 2-way conflict marker block (`<<<<<<< `, `=======`, `>>>>>>> `).
    Raises `ValueError` when the hunk is structurally invalid or mismatches with `accept_conflicts=False`.
    """
    if not _check_hunk_valid(hunk):
        raise ValueError(
            f"Invalid CleanPatchHunk bounds: [{hunk.t_start}, {hunk.t_end})"
        )
    start_idx, end_idx = hunk.t_start, hunk.t_end
    if _check_hunk_matches(
        lines,
        hunk,
        src_has_eof_nl=src_has_eof_nl,
    ):
        return [*lines[:start_idx], *hunk.new_lines, *lines[end_idx:]]
    if not accept_conflicts:
        raise ValueError(
            f"CleanPatchHunk mismatch at [{start_idx}, {end_idx}) with accept_conflicts=False"
        )
    actual_slice = list(lines[start_idx:end_idx])
    conflict_replacement = _format_hunk_2way_conflict(
        actual_slice, hunk.old_lines, hunk.new_lines
    )
    return [*lines[:start_idx], *conflict_replacement, *lines[end_idx:]]


def _resolve_step1_eof_newline(
    src_lines: Sequence[str],
    last_hunk: CleanPatchHunk,
    src_has_eof_nl: bool,
) -> bool:
    """Resolves the output file's trailing newline state after applying Step 1 `clean_hunks`.

    A last hunk reaching (or, when mismatched, overshooting) the end of `src_lines` owns the EOF state.
    """
    hunk_at_eof = last_hunk.t_end >= len(src_lines)
    last_hunk_active = hunk_at_eof and _check_hunk_matches(
        src_lines,
        last_hunk,
        src_has_eof_nl=src_has_eof_nl,
    )
    return choose(
        not hunk_at_eof, src_has_eof_nl,
        last_hunk_active and last_hunk.is_new_eof_nl_valid, last_hunk.new_eof_newline,
        True,
    )


def _apply_step1_clean_hunks(
    src_file: Path,
    clean_hunks: Sequence[CleanPatchHunk],
    accept_conflicts: bool = False,
) -> bool:
    """Applies structured `CleanPatchHunk` slices to `src_file` in reverse order.

    Preserves the file's dominant line ending and writes atomically; returns `False` when `src_file`
    is missing, unreadable, binary, unwritable, or a hunk mismatches with `accept_conflicts=False`.
    """
    if not clean_hunks:
        return True
    src_text = read_source_text(src_file)
    if src_text is None:
        return False

    rev_hunks = list(reversed(clean_hunks))
    try:
        merged_lines = reduce(
            lambda cur_lines, h: _apply_hunk_to_lines(
                cur_lines,
                h,
                accept_conflicts,
                src_has_eof_nl=src_text.has_eof_newline,
            ),
            rev_hunks,
            list(src_text.lines),
        )
    except ValueError:
        return False

    final_eof_nl = _resolve_step1_eof_newline(
        src_text.lines,
        clean_hunks[-1],
        src_text.has_eof_newline,
    )
    return write_source_lines(src_file, merged_lines, final_eof_nl, src_text.line_ending)


def _format_conflict_cluster_diff3(
    cluster: ConflictCluster,
) -> Tuple[str, ...]:
    """Formats a single 3-way `ConflictCluster` into newline-stripped `diff3` marker lines."""
    return (
        "<<<<<<< ",
        *cluster.t_lines,
        "||||||| ",
        *cluster.r_lines,
        "=======",
        *cluster.h_lines,
        ">>>>>>> ",
    )


def splice_conflict_clusters_diff3(
    t_clean_lines: Sequence[str],
    conflict_clusters: Sequence[ConflictCluster],
) -> Tuple[str, ...]:
    """Purely splices Step 2 `diff3` conflict marker blocks onto `t_clean_lines` at `[t_clean_start, t_clean_end)`."""
    return splice_spans(t_clean_lines,
        tuple(map(lambda c: SpliceSpan(
                start=c.t_clean_start,
                end=c.t_clean_end,
                replacement=_format_conflict_cluster_diff3(c),
            ),
            conflict_clusters,
        )),
    )


def _apply_step2_conflict_clusters(
    src_file: Path,
    conflict_clusters: Sequence[ConflictCluster],
) -> bool:
    """Injects Step 2 3-way conflict clusters onto `T_clean` (`src_file` after Step 1).

    Preserves the dominant line ending and returns `False` (instead of raising) on missing,
    unreadable, binary, or unwritable files.
    """
    if not conflict_clusters:
        return True
    t_clean = read_source_text(src_file)
    if t_clean is None:
        return False

    merged_lines = splice_conflict_clusters_diff3(t_clean.lines, conflict_clusters)
    # step 2 always conflicts,
    # so always add a trailing newline if the last cluster touches EOF,
    # otherwise preserve the original EOF state
    touches_eof = conflict_clusters[-1].t_clean_end == len(t_clean.lines)
    final_eof_nl = choose(touches_eof, True, t_clean.has_eof_newline)
    return write_source_lines(src_file, merged_lines, final_eof_nl, t_clean.line_ending)


def apply_source_patch(
    src_file: Path,
    patch_content: AdoptPatch,
    accept_conflicts: bool = False,
) -> bool:
    """Applies a structured `AdoptPatch` in two steps to `src_file` in pure Python.

    Two-Step Execution for `AdoptPatch`:
    1. Step 1 (Clean Hunks: `T -> T_clean`):
       Applies `patch_content.clean_hunks` directly in Python.
       - If `patch_content.conflict_clusters` is non-empty and `clean_hunks` fails to
         match `src_file`, raises `SafeguardError` (because Step 2's `[t_clean_start, t_clean_end)`
         coordinates depend on Step 1 applying cleanly).
       - If `patch_content.conflict_clusters` is empty and `clean_hunks` has a conflict on
         a static file, writes 2-way conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`) when
         `accept_conflicts=True`, or returns `False` when `accept_conflicts=False`.
    2. Step 2 (Conflict Clusters: `T_clean -> T_merged`):
       When `conflict_clusters` is non-empty and `accept_conflicts=True`, injects 3-way `diff3`
       conflict blocks (`<<<<<<<`, `|||||||`, `=======`, `>>>>>>>`) at `[t_clean_start, t_clean_end)`
       in a single forward `splice_spans` pass over disjoint, sorted clusters so adjacent clean
       edits and conflict anchors never collide.

    Both steps split lines only on `\\r\\n` / `\\n` / `\\r`, preserve the file's dominant line ending and
    undecodable bytes, refuse binary files, and write atomically via `file_ops.write_file`.
    """
    if patch_content.has_conflict and not patch_content.has_changes:
        return False
    if patch_content.conflict_clusters:
        if _check_patch_hunks_conflict(src_file, patch_content.clean_hunks):
            raise SafeguardError(
                f"Step 1 clean hunks failed to match '{src_file.as_posix()}' while Step 2 "
                "conflict clusters are present."
            )
        if not accept_conflicts:
            return False
        if not _apply_step1_clean_hunks(
            src_file, patch_content.clean_hunks, accept_conflicts=False
        ):
            return False
        return _apply_step2_conflict_clusters(
            src_file, patch_content.conflict_clusters
        )

    return _apply_step1_clean_hunks(
        src_file,
        patch_content.clean_hunks,
        accept_conflicts=accept_conflicts,
    )
